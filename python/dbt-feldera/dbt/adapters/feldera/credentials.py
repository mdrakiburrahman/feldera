import logging
from dataclasses import dataclass
from typing import Any, Optional

from dbt.adapters.contracts.connection import Credentials

logger = logging.getLogger(__name__)


@dataclass
class FelderaCredentials(Credentials):
    """
    Connection credentials for the Feldera dbt adapter.

    Configured via ``profiles.yml``:

    .. code-block:: yaml

        my_project:
          target: dev
          outputs:
            dev:
              type: feldera
              host: "http://localhost:8080"
              api_key: "apikey:..."
              schema: "my_pipeline"
              compilation_profile: dev
              workers: 4
              no_progress_timeout: 3600
              seed_ingress_timeout: 86400
    """

    host: str = "http://localhost:8080"
    api_key: Optional[str] = None
    pipeline_name: Optional[str] = None
    compilation_profile: str = "dev"
    spark_compat: bool = False
    workers: int = 4
    runtime_config: Optional[dict[str, Any]] = None
    timeout: int = 3600
    no_progress_timeout: Optional[int] = None
    pipeline_start_mode: str = "running"
    pipeline_create_only: bool = False
    seed_input_mode: str = "http"
    seed_input_writer_root: Optional[str] = None
    seed_input_runtime_root: Optional[str] = None
    # Seconds a seed push may wait for an unreachable pipeline, e.g. during a catchup commit.
    seed_ingress_timeout: int = 86400

    @property
    def progress_timeout(self) -> int:
        return self.timeout if self.no_progress_timeout is None else self.no_progress_timeout

    @property
    def type(self) -> str:
        return "feldera"

    @property
    def unique_field(self) -> str:
        return self.host

    def _connection_keys(self):
        return (
            "host",
            "pipeline_name",
            "database",
            "schema",
            "compilation_profile",
            "spark_compat",
            "workers",
            "pipeline_start_mode",
            "pipeline_create_only",
            "seed_input_mode",
            "seed_input_writer_root",
            "seed_input_runtime_root",
        )
