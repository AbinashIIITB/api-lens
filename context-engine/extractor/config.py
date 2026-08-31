import tree_sitter
import tree_sitter_python as tspython
import tree_sitter_javascript as tsjavascript
import tree_sitter_typescript as tstypescript

PY_LANGUAGE   = tree_sitter.Language(tspython.language())
JS_LANGUAGE   = tree_sitter.Language(tsjavascript.language())
TS_LANGUAGE   = tree_sitter.Language(tstypescript.language_typescript())
TSX_LANGUAGE  = tree_sitter.Language(tstypescript.language_tsx())

LANG_MAP: dict[str, tree_sitter.Language] = {
    ".py":   PY_LANGUAGE,
    ".js":   JS_LANGUAGE,
    ".mjs":  JS_LANGUAGE,
    ".cjs":  JS_LANGUAGE,
    ".ts":   TS_LANGUAGE,
    ".tsx":  TSX_LANGUAGE,
    # FUTURE: add Java support
}

SKIP_DIRS = {
    "node_modules", ".git", "__pycache__", ".venv", "venv",
    "dist", "build", ".next", ".nuxt", "target", ".idea",
    ".vscode", "coverage", ".tox", "egg-info",
}
