"""
@file base_client.py
@brief Wrapper around the LSP client dependency.
"""
from contextlib import AsyncExitStack
from pathlib import Path
from lsp_client import Position
from lsp.models import (
    Position as ModelPosition,
    Range,
    Location,
    Definition,
    Reference,
    DocumentSymbol,
)


class LSPClient:
    """
    Provides a simple interface for communicating with an LSP server.

    This class should not contain language-specific logic.
    """

    def __init__(
        self,
        workspace_path: str | Path,
        client_class
    ):
       
        self.workspace_path = Path(workspace_path).resolve()
        self._client = client_class(workspace=self.workspace_path)

        self._exit_stack = AsyncExitStack()

    async def __aenter__(self):
        """
        Start the LSP client and enter the async context.

        Returns:
            LSPClient: The instance of the LSPClient.
        """
        self._client = await self._exit_stack.enter_async_context(self._client)

        return self
    
    async def __aexit__(self, exc_type, exc_value, traceback):
        """
        Exit the async context and clean up resources.
        
        Returns:
            None
        """
        
        return await self._exit_stack.__aexit__(exc_type, exc_value, traceback)

    def set_request_timeout(self, seconds: float):
        """
        Set how long one request (including the server's start-up handshake)
        may take. lsp-client's default of 10 s is shorter than csharp-ls
        needs to load a project before its first answer.
        Args:
            seconds: The time limit in seconds.
        """
        self._client.request_timeout = seconds


    async def open_file(self, file_path: str | Path, file_content: str):
        """
        Notify the server that a file has been opened.
        Args:
            file_path: The path to the file being opened.
            file_content: The content of the file being opened.

        """
        file_path = Path(file_path).resolve()

        relative_path = file_path.relative_to(self.workspace_path)

        await self._client.notify_text_document_opened(relative_path, file_content)


    async def get_definitions(self, file_path, line: int, character: int):
        """
        Get definitions at a particular position.
        Args:
            file_path: The path to the file.
            line: The line number (0-based).
            character: The character offset on the line (0-based).
        Returns:
            A list of Definition objects representing the definitions found at the specified position.

        """

        file_path = Path(file_path).resolve()
        relative_path = file_path.relative_to(self.workspace_path)
        position = Position(line=line, character=character)

        results = await self._client.request_definition(relative_path, position)
        
        return [Definition(location=self._convert_location(location)) for location in self._as_list(results)]
    


    async def get_references(self, file_path, line: int, character: int, include_declaration: bool = True):
        """
        Get references at a particular position.
        Args:
            file_path: The path to the file.
            line: The line number (0-based).
            character: The character offset on the line (0-based).
            include_declaration: Whether to include the declaration in the results.

        Returns:
            A list of Reference objects representing the references found at the specified position.
        """

        file_path = Path(file_path).resolve()
        relative_path = file_path.relative_to(self.workspace_path)

        position = Position(line=line, character=character)

        results =  await self._client.request_references(
                    relative_path,
                    position,
        )

        return [Reference(location=self._convert_location(location)) for location in self._as_list(results)]
    

    async def get_document_symbols(self, file_path):
        """
        Get document symbols for a particular file.
        Args:
            file_path: The path to the file.
        Returns:
            A list of DocumentSymbol objects representing the symbols found in the specified file.
        """
        file_path = Path(file_path).resolve()
        relative_path = file_path.relative_to(self.workspace_path)

        results = await self._client.request_document_symbol(relative_path)

        if results is None:
            return []
        
        return [self._convert_document_symbol(symbol) for symbol in results]

    
    def supports(self, provider: str) -> bool | None:
        """
        Whether the server advertised a capability ("definitionProvider",
        "referencesProvider"). None when the capabilities cannot be read, so
        the caller may try once and fall back on failure.
        """
        capabilities = None
        for owner in (self._client, getattr(self._client, "_server", None)):
            if owner is None:
                continue
            for attr in ("server_capabilities", "capabilities", "_server_capabilities"):
                value = getattr(owner, attr, None)
                if value is not None and not callable(value):
                    capabilities = value
                    break
            if capabilities is not None:
                break
        if capabilities is None:
            return None
        snake = "".join("_" + c.lower() if c.isupper() else c for c in provider)
        if isinstance(capabilities, dict):
            value = capabilities.get(provider, capabilities.get(snake))
        else:
            value = getattr(capabilities, snake, getattr(capabilities, provider, None))
        return bool(value)

    @staticmethod
    def _as_list(results):
        """Answers may be None, one Location, or a list of Locations or LocationLinks."""
        if results is None:
            return []
        return list(results) if isinstance(results, (list, tuple)) else [results]

    def _convert_location(self, location) -> Location:
            """
            Convert a Location, or a LocationLink (target_uri with
            target_selection_range / target_range), to the internal Location.
            """
            uri = getattr(location, "uri", None) or getattr(location, "target_uri", None)
            span = (
                getattr(location, "range", None)
                or getattr(location, "target_selection_range", None)
                or getattr(location, "target_range", None)
            )
            return Location(
                file_path=str(uri),
                range=Range(
                    start=ModelPosition(line=span.start.line, character=span.start.character),
                    end=ModelPosition(line=span.end.line, character=span.end.character)
                )
            )
    
    def _convert_document_symbol(self, symbol) -> DocumentSymbol:
        """
        Convert a document symbol from the LSP client to the internal DocumentSymbol model.
        Args:
            symbol: The document symbol object from the LSP client.
        Returns:
            DocumentSymbol: The converted DocumentSymbol object.
        """

        # Servers without hierarchical symbols send a flat SymbolInformation
        # list: a location instead of ranges, and no children or detail.
        if not hasattr(symbol, "selection_range"):
            location_range = self._convert_range(symbol.location.range)
            return DocumentSymbol(
                name=symbol.name,
                kind=symbol.kind.value,
                range=location_range,
                selection_range=location_range,
            )

        converted_children = []

        if symbol.children:
            for child in symbol.children:
                converted_children.append(self._convert_document_symbol(child))
            
        return DocumentSymbol(
            name=symbol.name,
            kind=symbol.kind.value,
            range=self._convert_range(symbol.range),
            selection_range=self._convert_range(symbol.selection_range),
            detail=symbol.detail,
            children=converted_children
        )
    
    def _convert_range(self, range) -> Range:
        """
        Convert a range from the LSP client to the internal Range model.
        Args:
            range: The range object from the LSP client.
        Returns:
            Range: The converted Range object.
        """
        return Range(
            start=ModelPosition(line=range.start.line, character=range.start.character),
            end=ModelPosition(line=range.end.line, character=range.end.character)
        )