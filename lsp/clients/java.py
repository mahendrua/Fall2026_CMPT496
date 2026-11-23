
from pathlib import Path

from lsp.base_client import LSPClient
from lsp_client.clients.jdtls import JdtlsClient


class JavaClient(LSPClient):
    """LSP adapter for Java using JdtlsClient."""

    # Checked on PATH before starting (see LSPManager.start_client).
    SERVER_PROGRAM = "jdtls"

    def __init__(self, workspace_path: str | Path):
        super().__init__(
            workspace_path=workspace_path,
            client_class=JdtlsClient,
        )
