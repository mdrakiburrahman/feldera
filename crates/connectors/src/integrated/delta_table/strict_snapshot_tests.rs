use super::distributed_snapshot_tests::{shard, stream_relation};
use super::{DeltaPhase, DeltaTableInputEndpointInner};
use crate::{
    PipelineState,
    integrated::DistributedInput,
    test::{engine_test, run_async},
};
use arrow::array::{BooleanArray, Int64Array, RecordBatch, StringArray};
use datafusion::{
    common::DataFusionError,
    physical_plan::{SendableRecordBatchStream, stream::RecordBatchStreamAdapter},
    prelude::SessionContext,
};
use delta_kernel::engine::arrow_conversion::TryFromArrow;
use deltalake::{
    kernel::{DataType, StructField},
    operations::create::CreateBuilder,
    protocol::SaveMode,
};
use feldera_adapterlib::{
    format::{BufferSize, ParseError},
    test::{ConnectorTestEngine, InputOptions, MockInputConsumer, TestCollection, WEIGHT_COLUMN},
    transport::{InputConsumer, Resume, Watermark},
};
use feldera_types::{adapter_stats::ConnectorHealth, config::FtModel};
use futures::StreamExt;
use parquet::arrow::arrow_reader::ParquetRecordBatchReaderBuilder;
use serde_json::{Value, json};
use std::{
    collections::BTreeMap,
    path::Path,
    sync::{
        Arc, Mutex, OnceLock,
        atomic::{AtomicBool, AtomicUsize, Ordering},
    },
    time::{Duration, Instant},
};

#[derive(Clone, Copy, PartialEq)]
enum Fault {
    None,
    BeforeRows,
    AfterPrefix,
}

struct Probe {
    uri: String,
    fault: Fault,
    attempts: AtomicUsize,
    prefix: Mutex<Option<RecordBatch>>,
    release_error: AtomicBool,
    release_retry: AtomicBool,
}

static PROBE: OnceLock<Mutex<Option<Arc<Probe>>>> = OnceLock::new();

async fn gate(flag: &AtomicBool) {
    let deadline = Instant::now() + Duration::from_secs(60);
    while !flag.load(Ordering::SeqCst) {
        assert!(
            Instant::now() < deadline,
            "stream observation gate timed out"
        );
        tokio::time::sleep(Duration::from_millis(2)).await;
    }
}

pub(super) fn wrap_stream(
    uri: &str,
    mut input: SendableRecordBatchStream,
) -> SendableRecordBatchStream {
    let probe = PROBE.get().and_then(|slot| {
        slot.lock()
            .unwrap()
            .as_ref()
            .filter(|p| p.uri == uri)
            .cloned()
    });
    let Some(probe) = probe else {
        return input;
    };
    let attempt = probe.attempts.fetch_add(1, Ordering::SeqCst);
    let schema = input.schema();
    let empty = RecordBatch::new_empty(schema.clone());
    let failure = || {
        DataFusionError::External(Box::new(std::io::Error::new(
            std::io::ErrorKind::ConnectionReset,
            "test-only transient snapshot stream reset",
        )))
    };
    let stream = async_stream::stream! {
        if attempt > 0 { gate(&probe.release_retry).await; }
        if attempt == 0 && probe.fault == Fault::BeforeRows {
            yield Ok(empty);
            yield Err(failure());
            return;
        }
        let mut first = true;
        while let Some(batch) = input.next().await {
            let batch = match batch { Ok(batch) => batch, Err(error) => { yield Err(error); return; } };
            if first && attempt == 0 {
                *probe.prefix.lock().unwrap() = Some(batch.clone());
            }
            yield Ok(batch);
            if first && attempt == 0 && probe.fault == Fault::AfterPrefix {
                gate(&probe.release_error).await;
                yield Err(failure());
                return;
            }
            first = false;
        }
    };
    Box::pin(RecordBatchStreamAdapter::new(schema, stream))
}

#[derive(Clone)]
struct Consumer {
    mock: MockInputConsumer,
    collection: Arc<dyn TestCollection>,
    events: Arc<Mutex<Vec<Value>>>,
}

impl Consumer {
    fn record(&self, mut event: Value) {
        event["flushed_rows"] = json!(self.collection.len());
        self.events.lock().unwrap().push(event);
    }
}

impl InputConsumer for Consumer {
    fn max_batch_size(&self) -> usize {
        self.mock.max_batch_size()
    }
    // Delta supports AtLeastOnce; the stock mock's ExactlyOnce hashes unsupported staged buffers.
    fn pipeline_fault_tolerance(&self) -> Option<FtModel> {
        Some(FtModel::AtLeastOnce)
    }
    fn parse_errors(&self, errors: Vec<ParseError>) {
        assert!(errors.is_empty(), "{errors:?}");
        self.mock.parse_errors(errors);
    }
    fn buffered(&self, amount: BufferSize) {
        self.mock.buffered(amount);
    }
    fn replayed(&self, amount: BufferSize, hash: u64) {
        self.mock.replayed(amount, hash);
    }
    fn extended(&self, amount: BufferSize, resume: Option<Resume>, watermarks: Vec<Watermark>) {
        self.record(
            json!({"kind":"extended","records":amount.records,"resume":format!("{resume:?}")}),
        );
        self.mock.extended(amount, resume, watermarks);
    }
    fn eoi(&self) {
        self.record(json!({"kind":"eoi"}));
        self.mock.eoi();
    }
    fn request_step(&self) {
        self.mock.request_step();
    }
    fn start_transaction(&self, label: Option<&str>) {
        self.record(json!({"kind":"start","label":label}));
        self.mock.start_transaction(label);
    }
    fn start_transaction_on_all_hosts(&self, label: Option<&str>) {
        self.record(json!({"kind":"start_all_hosts","label":label}));
        self.mock.start_transaction_on_all_hosts(label);
    }
    fn commit_transaction(&self) {
        self.record(json!({"kind":"commit"}));
        self.mock.commit_transaction();
    }
    fn open_transaction(&self) -> Option<Option<i64>> {
        self.mock.open_transaction()
    }
    fn completion_watcher(
        &self,
    ) -> Option<tokio::sync::watch::Receiver<feldera_types::coordination::Completion>> {
        self.mock.completion_watcher()
    }
    fn set_input_share(&self, mine: usize, total: usize) {
        self.record(json!({"kind":"share","mine":mine,"total":total}));
        self.mock.set_input_share(mine, total);
    }
    fn error(&self, fatal: bool, error: anyhow::Error, tag: Option<&'static str>) {
        self.record(json!({"kind":"error","fatal":fatal,"message":format!("{error:#}")}));
        self.mock.error(fatal, error, tag);
    }
    fn update_connector_health(&self, health: ConnectorHealth) {
        self.record(json!({"kind":"health","health":health}));
        self.mock.update_connector_health(health);
    }
}

fn rows(batches: &[RecordBatch]) -> Vec<Value> {
    let mut buffer = Vec::new();
    let mut writer = arrow::json::ArrayWriter::new(&mut buffer);
    writer
        .write_batches(&batches.iter().collect::<Vec<_>>())
        .unwrap();
    writer.finish().unwrap();
    drop(writer);
    serde_json::from_slice(&buffer).unwrap()
}

fn multiset(rows: &[Value]) -> BTreeMap<String, i64> {
    let mut result = BTreeMap::new();
    for row in rows {
        let mut row = row.as_object().unwrap().clone();
        let weight = row.remove(WEIGHT_COLUMN).map_or(1, |w| w.as_i64().unwrap());
        let ordered = row.iter().collect::<BTreeMap<_, _>>();
        *result
            .entry(serde_json::to_string(&ordered).unwrap())
            .or_default() += weight;
    }
    result
}

fn physical_rows(path: &Path) -> Vec<Value> {
    let reader = ParquetRecordBatchReaderBuilder::try_new(std::fs::File::open(path).unwrap())
        .unwrap()
        .build()
        .unwrap();
    rows(&reader.map(Result::unwrap).collect::<Vec<_>>())
}

fn evidence(name: &str, value: Value) {
    if let Ok(root) = std::env::var("FELDERA_STRICT_SNAPSHOT_EVIDENCE") {
        std::fs::write(
            Path::new(&root).join(format!("{name}.json")),
            serde_json::to_vec_pretty(&value).unwrap(),
        )
        .unwrap();
    }
}

#[engine_test]
pub fn distributed_snapshot_partial_read_policy(engine: &dyn ConnectorTestEngine) {
    run_async(async {
        super::super::test::init_logging();
        let dir = tempfile::TempDir::new().unwrap();
        let uri = format!("file://{}", dir.path().display());
        let relation = stream_relation();
        let schema = engine
            .input_collection(&relation, &InputOptions::default())
            .unwrap()
            .schema();
        let fields = schema
            .fields()
            .iter()
            .map(|f| {
                StructField::new(
                    f.name(),
                    DataType::try_from_arrow(f.data_type()).unwrap(),
                    f.is_nullable(),
                )
            })
            .collect::<Vec<_>>();
        let mut table = CreateBuilder::new()
            .with_location(&uri)
            .with_save_mode(SaveMode::Ignore)
            .with_columns(fields)
            .await
            .unwrap();
        let mut generated = Vec::new();
        let mut last_append = Vec::new();
        for file in 0..6_i64 {
            let ids = (file * 5000..(file + 1) * 5000)
                .flat_map(|id| [id, id])
                .collect::<Vec<_>>();
            last_append = ids
                .iter()
                .map(|id| json!({"id":id,"b":id%2==0,"i":id+100,"s":format!("business-{id}")}))
                .collect::<Vec<_>>();
            generated.extend(last_append.clone());
            let batch = RecordBatch::try_new(
                schema.clone(),
                vec![
                    Arc::new(Int64Array::from(ids.clone())),
                    Arc::new(BooleanArray::from(
                        ids.iter().map(|id| id % 2 == 0).collect::<Vec<_>>(),
                    )),
                    Arc::new(Int64Array::from(
                        ids.iter().map(|id| id + 100).collect::<Vec<_>>(),
                    )),
                    Arc::new(StringArray::from(
                        ids.iter()
                            .map(|id| format!("business-{id}"))
                            .collect::<Vec<_>>(),
                    )),
                ],
            )
            .unwrap();
            table = table
                .write(vec![batch])
                .with_save_mode(SaveMode::Append)
                .await
                .unwrap();
        }
        #[allow(deprecated)]
        let mut paths = table
            .snapshot()
            .unwrap()
            .log_data()
            .iter()
            .map(|f| f.add_action().path)
            .collect::<Vec<_>>();
        paths.sort();
        assert_eq!(paths.len(), 6);
        let mut source = Vec::new();
        let mut expected_shard = Vec::new();
        for (index, path) in paths.iter().enumerate() {
            let data = physical_rows(&dir.path().join(path));
            source.extend(data.clone());
            if (index % 3 + 1) % 3 == 1 {
                expected_shard.extend(data);
            }
        }
        assert_eq!(multiset(&source), multiset(&generated));
        assert_eq!(expected_shard.len(), 20000);
        let version = table.version().unwrap();
        evidence(
            "source",
            json!({"version":version,"files":paths,"source_rows":source.len(),
            "host":1,"n_hosts":3,"home":1,"expected_shard":multiset(&expected_shard),
            "last_append":multiset(&last_append)}),
        );

        for (name, strict, fault, follow_only) in [
            ("strict-clean", Some(true), Fault::None, false),
            (
                "strict-before-first-row",
                Some(true),
                Fault::BeforeRows,
                false,
            ),
            (
                "strict-flushed-prefix",
                Some(true),
                Fault::AfterPrefix,
                false,
            ),
            ("default-flushed-prefix", None, Fault::AfterPrefix, false),
            ("strict-follow-prefix", Some(true), Fault::AfterPrefix, true),
        ] {
            let collection: Arc<dyn TestCollection> = Arc::from(
                engine
                    .input_collection(&relation, &InputOptions::default())
                    .unwrap(),
            );
            let consumer = Consumer {
                mock: MockInputConsumer::new(),
                collection: collection.clone(),
                events: Arc::new(Mutex::new(Vec::new())),
            };
            consumer.mock.on_error(Some(Box::new(|fatal, error| {
                assert!(fatal && error.to_string().contains("'fail_on_partial_snapshot'"));
            })));
            let mut config = json!({"uri":uri,"mode":"snapshot_and_follow",
                "transaction_mode":"catchup","max_retries":1});
            if let Some(strict) = strict {
                config["fail_on_partial_snapshot"] = json!(strict);
            }
            if follow_only {
                config["mode"] = json!("follow");
                config["version"] = json!(version - 1);
            }
            let endpoint = Arc::new(DeltaTableInputEndpointInner::new(
                "strict-snapshot.delta",
                serde_json::from_value(config).unwrap(),
                SessionContext::new(),
                Box::new(consumer.clone()),
                relation.clone(),
                None,
                Some(DistributedInput {
                    shard: shard(1),
                    choice: Some(json!(if follow_only { version - 1 } else { version })),
                }),
            ));
            assert_eq!(endpoint.config.batch_size, None);
            assert_eq!(endpoint.config.scan_parallelism, None);
            assert_eq!(endpoint.config.num_parsers, None);
            let probe = Arc::new(Probe {
                uri: uri.clone(),
                fault,
                attempts: AtomicUsize::new(0),
                prefix: Mutex::new(None),
                release_error: AtomicBool::new(false),
                release_retry: AtomicBool::new(false),
            });
            *PROBE.get_or_init(|| Mutex::new(None)).lock().unwrap() = Some(probe.clone());
            let stream = collection
                .input_handle()
                .handle
                .configure_arrow_deserializer(super::delta_input_serde_config())
                .unwrap();
            let (sender, receiver) = tokio::sync::watch::channel(PipelineState::Running);
            let (init_sender, mut init_receiver) = tokio::sync::mpsc::channel(1);
            let done = AtomicBool::new(false);
            let failed_partial =
                strict == Some(true) && fault == Fault::AfterPrefix && !follow_only;
            let worker = async {
                endpoint
                    .clone()
                    .worker_task(stream, receiver, init_sender)
                    .await;
                done.store(true, Ordering::SeqCst);
            };
            let observer = async {
                init_receiver.recv().await.unwrap().unwrap();
                let deadline = Instant::now() + Duration::from_secs(60);
                let mut prefix = Vec::new();
                let mut after_error = Value::Null;
                loop {
                    if !endpoint.queue.is_empty() {
                        endpoint.queue(false);
                    }
                    if fault == Fault::AfterPrefix && !probe.release_error.load(Ordering::SeqCst) {
                        let batch = probe.prefix.lock().unwrap().clone();
                        if let Some(batch) = batch {
                            if batch.num_rows() > 0
                                && collection.len() == batch.num_rows()
                                && endpoint.queue.is_empty()
                            {
                                prefix = rows(&[batch]);
                                assert_eq!(
                                    multiset(&rows(&collection.batches().unwrap())),
                                    multiset(&prefix)
                                );
                                probe.release_error.store(true, Ordering::SeqCst);
                            }
                        }
                    }
                    if probe.attempts.load(Ordering::SeqCst) == 2
                        && !probe.release_retry.load(Ordering::SeqCst)
                    {
                        let actual = multiset(&rows(&collection.batches().unwrap()));
                        assert_eq!(actual, multiset(&prefix));
                        after_error =
                            json!({"rows":actual,"events":consumer.events.lock().unwrap().clone()});
                        probe.release_retry.store(true, Ordering::SeqCst);
                    }
                    if done.load(Ordering::SeqCst) {
                        break;
                    }
                    let commits = consumer
                        .events
                        .lock()
                        .unwrap()
                        .iter()
                        .filter(|e| e["kind"] == "commit")
                        .count();
                    if !failed_partial
                        && commits == if follow_only { 2 } else { 1 }
                        && endpoint.queue.is_empty()
                        && matches!(
                            endpoint.metrics.phase.load(Ordering::Relaxed),
                            DeltaPhase::Follow
                        )
                        && (fault != Fault::AfterPrefix
                            || probe.attempts.load(Ordering::SeqCst) == 2)
                    {
                        sender.send(PipelineState::Terminated).unwrap();
                    }
                    assert!(
                        Instant::now() < deadline,
                        "{name}: native worker did not finish"
                    );
                    tokio::time::sleep(Duration::from_millis(2)).await;
                }
                if !endpoint.queue.is_empty() {
                    endpoint.queue(false);
                }
                (prefix, after_error)
            };
            let ((), (prefix, after_error)) = tokio::join!(worker, observer);
            let expected = if follow_only {
                &last_append
            } else {
                &expected_shard
            };
            let mut expected_delivery = if failed_partial {
                Vec::new()
            } else {
                expected.clone()
            };
            expected_delivery.extend(prefix.clone());
            let delivered = rows(&collection.batches().unwrap());
            assert_eq!(multiset(&delivered), multiset(&expected_delivery), "{name}");
            assert!(delivered.iter().all(|r| r[WEIGHT_COLUMN] == 1));
            let events = consumer.events.lock().unwrap().clone();
            let count = |kind| events.iter().filter(|e| e["kind"] == kind).count();
            let attempts = probe.attempts.load(Ordering::SeqCst);
            assert_eq!(
                attempts,
                if fault == Fault::None || failed_partial {
                    1
                } else {
                    2
                }
            );
            assert_eq!(count("eoi"), 0);
            if failed_partial {
                assert!(!prefix.is_empty() && prefix.len() < expected.len());
                assert_eq!(count("error"), 1);
                let error = events.iter().find(|e| e["kind"] == "error").unwrap();
                assert_eq!(error["fatal"], true);
                let message = error["message"].as_str().unwrap();
                assert!(
                    message.contains("test-only transient snapshot stream reset"),
                    "{message}"
                );
                assert!(
                    message.contains("partially delivered") && message.contains("prevents retry")
                );
                assert_eq!(count("commit"), 0);
                assert!(consumer.mock.state().transaction_in_progress);
                assert!(endpoint.last_resume_status.lock().unwrap().is_none());
                assert_eq!(
                    endpoint
                        .metrics
                        .snapshot_completed_ts
                        .load(Ordering::Relaxed),
                    0
                );
                assert!(matches!(
                    endpoint.metrics.phase.load(Ordering::Relaxed),
                    DeltaPhase::LoadingSnapshot
                ));
                assert!(
                    !events
                        .iter()
                        .any(|e| e["kind"] == "share" && e["total"] == 1)
                );
            } else {
                assert_eq!(count("error"), 0);
                assert_eq!(count("commit"), if follow_only { 2 } else { 1 });
                assert!(!consumer.mock.state().transaction_in_progress);
                assert!(
                    !endpoint
                        .last_resume_status
                        .lock()
                        .unwrap()
                        .as_ref()
                        .unwrap()
                        .snapshot_pending
                );
            }
            if !follow_only {
                assert_eq!(count("start_all_hosts"), 1);
                assert_eq!(count("start"), 0);
                assert!(
                    events
                        .iter()
                        .any(|e| e["kind"] == "share" && e["mine"] == 2 && e["total"] == 6)
                );
            }
            evidence(
                name,
                json!({"case":name,"source_version":version,"source_rows":source.len(),
                "expected_rows":expected.len(),"prefix_rows":prefix.len(),"flushed_rows":delivered.len(),
                "attempts":attempts,"events":events,"prefix":multiset(&prefix),
                "delivered":multiset(&delivered),"after_error_before_retry":after_error,
                "scope":"public connector worker and parser queue; mock flush updates, not committed circuit or coordinator",
                "mock":"AtLeastOnce; open_transaction=None; no coordinator acknowledgements simulated"}),
            );
            println!(
                "STRICT_SNAPSHOT_CASE {name} source={} prefix={} flushed={} attempts={attempts} fatal={} commits={}",
                expected.len(),
                prefix.len(),
                delivered.len(),
                count("error"),
                count("commit")
            );
            *PROBE.get().unwrap().lock().unwrap() = None;
        }
        let final_table = deltalake::open_table(url::Url::parse(&uri).unwrap())
            .await
            .unwrap();
        assert_eq!(final_table.version(), Some(version));
        let final_rows = paths
            .iter()
            .flat_map(|p| physical_rows(&dir.path().join(p)))
            .collect::<Vec<_>>();
        assert_eq!(multiset(&final_rows), multiset(&generated));
        println!(
            "STRICT_SNAPSHOT_SOURCE_UNCHANGED version={version} rows={}",
            final_rows.len()
        );
    });
}
