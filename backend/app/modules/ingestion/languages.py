"""Language detection from file name, extension and shebang.

Deterministic and cheap: no ML, no content sniffing beyond the first line.
``.h`` is mapped to C++ because C++ is a priority language and tree-sitter's
C++ grammar parses most C headers correctly; the reverse is not true.
"""

from __future__ import annotations

from pathlib import PurePosixPath

EXTENSIONS: dict[str, str] = {
    ".py": "python", ".pyi": "python",
    ".js": "javascript", ".mjs": "javascript", ".cjs": "javascript", ".jsx": "javascript",
    ".ts": "typescript", ".mts": "typescript", ".cts": "typescript", ".tsx": "typescript",
    ".java": "java",
    ".c": "c",
    ".h": "cpp", ".hpp": "cpp", ".hh": "cpp", ".hxx": "cpp",
    ".cpp": "cpp", ".cc": "cpp", ".cxx": "cpp", ".c++": "cpp", ".ipp": "cpp",
    ".go": "go", ".rs": "rust", ".rb": "ruby", ".php": "php", ".cs": "csharp",
    ".kt": "kotlin", ".kts": "kotlin", ".swift": "swift", ".scala": "scala",
    ".sh": "shell", ".bash": "shell", ".zsh": "shell",
    ".sql": "sql",
    ".md": "markdown", ".mdx": "markdown", ".rst": "restructuredtext", ".txt": "text",
    ".json": "json", ".yaml": "yaml", ".yml": "yaml", ".toml": "toml",
    ".ini": "ini", ".cfg": "ini", ".xml": "xml",
    ".html": "html", ".htm": "html", ".css": "css", ".scss": "scss", ".less": "less",
    ".vue": "vue", ".svelte": "svelte",
    ".proto": "protobuf", ".graphql": "graphql", ".gql": "graphql",
    ".tf": "terraform", ".gradle": "groovy", ".groovy": "groovy",
}  # fmt: skip

FILENAMES: dict[str, str] = {
    "dockerfile": "dockerfile",
    "makefile": "make",
    "gnumakefile": "make",
    "cmakelists.txt": "cmake",
    "jenkinsfile": "groovy",
    "gemfile": "ruby",
    "rakefile": "ruby",
    "procfile": "text",
}

_SHEBANGS = {"python": "python", "node": "javascript", "bash": "shell", "sh": "shell"}

# Languages Tree-sitter parsing targets first (Phase 3).
PARSEABLE_LANGUAGES = frozenset({"python", "javascript", "typescript", "java", "cpp", "c"})


def detect_language(path: str, head: bytes | None = None) -> str | None:
    p = PurePosixPath(path)
    name = p.name.lower()
    if name in FILENAMES:
        return FILENAMES[name]
    if name.startswith("dockerfile."):
        return "dockerfile"
    suffix = p.suffix.lower()
    if suffix in EXTENSIONS:
        return EXTENSIONS[suffix]
    if head and head.startswith(b"#!"):
        first_line = head.split(b"\n", 1)[0].decode("ascii", "ignore")
        tokens = first_line[2:].replace("/usr/bin/env", " ").split()
        if tokens:
            interpreter = PurePosixPath(tokens[0]).name.rstrip("0123456789.")
            return _SHEBANGS.get(interpreter)
    return None
