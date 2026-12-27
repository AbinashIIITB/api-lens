import ast
import asyncio
import logging
import re
import subprocess
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional

from models.ast_models import DiscoveredEndpoint, EndpointContext, EndpointContract
from generator.schema_analyzer import analyze_endpoint_contract
from generator.pytest_generator import render_pytest_conftest, render_pytest_suite
from generator.jest_generator import render_jest_config, render_jest_helper, render_jest_suite
from llm.synthesizer import generate_test_code, has_llm_credentials

logger = logging.getLogger(__name__)


@dataclass
class GeneratedEndpointTest:
    method: str
    route: str
    framework: str
    test_framework: str
    filename: str
    code: str
    test_count: int
    contract: EndpointContract
    used_llm: bool = False
    warning: Optional[str] = None
    saved_path: Optional[str] = None


@dataclass
class GeneratedSuiteBundle:
    test_framework: str
    support_files: dict[str, str] = field(default_factory=dict)
    endpoint_tests: list[GeneratedEndpointTest] = field(default_factory=list)
    saved_files: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "test_framework": self.test_framework,
            "total_endpoints": len(self.endpoint_tests),
            "total_tests": sum(t.test_count for t in self.endpoint_tests),
            "saved_files": self.saved_files,
            "warnings": self.warnings,
            "support_files": {k: v for k, v in self.support_files.items()},
            "tests": [
                {
                    "method": t.method,
                    "route": t.route,
                    "framework": t.framework,
                    "test_framework": t.test_framework,
                    "filename": t.filename,
                    "test_count": t.test_count,
                    "used_llm": t.used_llm,
                    "warning": t.warning,
                    "saved_path": t.saved_path,
                    "contract": asdict(t.contract),
                    "code": t.code,
                }
                for t in self.endpoint_tests
            ],
        }


def resolve_test_framework(requested: str, endpoints: list[DiscoveredEndpoint]) -> str:
    """Resolve `'auto'` to `'jest'` for JS/TS Express repos and `'pytest'` otherwise."""
    req = (requested or "auto").lower().strip()
    if req in ("pytest", "jest"):
        return req

    js_count = sum(
        1 for ep in endpoints
        if ep.framework == "express" or ep.file_path.endswith((".js", ".mjs", ".cjs", ".ts", ".tsx"))
    )
    py_count = sum(
        1 for ep in endpoints
        if ep.framework in ("fastapi", "flask") or ep.file_path.endswith(".py")
    )
    if js_count > py_count:
        return "jest"
    return "pytest"


def _count_test_cases(code: str, test_framework: str) -> int:
    if test_framework == "pytest":
        try:
            tree = ast.parse(code)
            total = 0
            for node in tree.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
                    mult = 1
                    for dec in node.decorator_list:
                        if (
                            isinstance(dec, ast.Call)
                            and isinstance(dec.func, ast.Attribute)
                            and dec.func.attr == "parametrize"
                            and len(dec.args) >= 2
                            and isinstance(dec.args[1], (ast.List, ast.Tuple))
                        ):
                            mult *= max(len(dec.args[1].elts), 1)
                    total += mult
            if total > 0:
                return total
        except Exception:
            pass
        defs = len(re.findall(r"^\s*(?:async\s+)?def\s+test_", code, re.MULTILINE))
        return max(defs, 1) if "def test_" in code else 0

    plain_tests = len(re.findall(r"\b(?:test|it)\s*\(", code))
    each_count = 0
    for m in re.finditer(r"\b(?:test|it)\.each\s*\(\s*(\[.*?\])\s*\)\s*\(", code, re.DOTALL):
        try:
            # Count top-level elements inside test.each([...]) using quick bracket balance
            arr = m.group(1)[1:-1].strip()
            if arr:
                depth = 0
                in_str: str | None = None
                escaped = False
                items = 1
                for ch in arr:
                    if escaped:
                        escaped = False
                        continue
                    if ch == "\\":
                        escaped = True
                        continue
                    if in_str:
                        if ch == in_str:
                            in_str = None
                        continue
                    if ch in ("'", '"', "`"):
                        in_str = ch
                    elif ch in "([{":
                        depth += 1
                    elif ch in ")]}":
                        depth -= 1
                    elif ch == "," and depth == 0:
                        items += 1
                each_count += items
        except Exception:
            each_count += 1
    total_js = plain_tests + each_count
    return max(total_js, 1) if total_js else 0


def _validate_generated_syntax(code: str, test_framework: str) -> tuple[bool, Optional[str]]:
    if test_framework == "pytest":
        try:
            ast.parse(code)
            return True, None
        except SyntaxError as exc:
            return False, f"Invalid Python syntax from LLM: {exc}"

    # Verify JS syntax with `node --check` if node is available
    try:
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as tmp:
            tmp.write(code)
            tmp_path = tmp.name
        try:
            proc = subprocess.run(
                ["node", "--check", tmp_path],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if proc.returncode != 0:
                return False, f"Invalid JS syntax from LLM: {proc.stderr.strip()}"
        finally:
            Path(tmp_path).unlink(missing_ok=True)
    except FileNotFoundError:
        pass
    except Exception as exc:
        logger.debug("JS syntax check skipped: %s", exc)
    return True, None


async def generate_test_suite_for_endpoint(
    ctx: EndpointContext,
    test_framework: str = "pytest",
    use_llm: bool = False,
) -> GeneratedEndpointTest:
    """Generate a runnable pytest or Jest edge-case test suite for one endpoint."""
    contract = analyze_endpoint_contract(ctx)

    if test_framework == "jest":
        filename, deterministic_code = render_jest_suite(contract)
    else:
        filename, deterministic_code = render_pytest_suite(contract)

    code = deterministic_code
    used_llm = False
    warning: Optional[str] = None

    if use_llm:
        if not has_llm_credentials():
            warning = "OPENAI_API_KEY not set; generated deterministic AST edge-case suite instead."
        else:
            try:
                llm_code = await generate_test_code(ctx, contract, test_framework)
                valid, err = _validate_generated_syntax(llm_code, test_framework)
                if valid and _count_test_cases(llm_code, test_framework) > 0:
                    code = llm_code
                    used_llm = True
                else:
                    warning = f"{err or 'LLM returned empty test suite'}; fell back to AST generator."
            except Exception as exc:
                logger.warning("LLM test generation failed for %s %s: %s", contract.method, contract.route, exc)
                warning = f"LLM generation failed ({exc}); fell back to AST generator."

    return GeneratedEndpointTest(
        method=contract.method,
        route=contract.route,
        framework=contract.framework,
        test_framework=test_framework,
        filename=filename,
        code=code,
        test_count=_count_test_cases(code, test_framework),
        contract=contract,
        used_llm=used_llm,
        warning=warning,
    )


def _dedupe_filename(filename: str, used: set[str]) -> str:
    if filename not in used:
        used.add(filename)
        return filename
    p = Path(filename)
    stem = p.stem
    suffix = "".join(p.suffixes)
    if filename.endswith(".test.js"):
        stem = filename[: -len(".test.js")]
        suffix = ".test.js"
    idx = 2
    while f"{stem}_{idx}{suffix}" in used:
        idx += 1
    unique = f"{stem}_{idx}{suffix}"
    used.add(unique)
    return unique


async def generate_test_suites(
    repo_path: str,
    contexts: list[EndpointContext],
    test_framework: str = "auto",
    use_llm: bool = False,
    save_to_disk: bool = False,
    output_dir: Optional[str] = None,
    base_url: Optional[str] = None,
) -> GeneratedSuiteBundle:
    """Generate runnable pytest or Jest edge-case test suites for all provided EndpointContexts."""
    repo = Path(repo_path).resolve()
    resolved_fw = resolve_test_framework(test_framework, [c.endpoint for c in contexts])

    default_base = base_url or ("http://localhost:3000" if resolved_fw == "jest" else "http://localhost:8000")
    support_files: dict[str, str] = {}
    if resolved_fw == "pytest":
        support_files["conftest.py"] = render_pytest_conftest(repo, base_url=default_base)
    else:
        support_files["apiClient.helper.js"] = render_jest_helper(repo, base_url=default_base)
        support_files["jest.config.cjs"] = render_jest_config()

    generated = await asyncio.gather(
        *[generate_test_suite_for_endpoint(ctx, resolved_fw, use_llm=use_llm) for ctx in contexts]
    )

    used_names: set[str] = set()
    warnings: list[str] = []
    for item in generated:
        item.filename = _dedupe_filename(item.filename, used_names)
        if item.warning and item.warning not in warnings:
            warnings.append(item.warning)

    saved_files: list[str] = []
    if save_to_disk:
        target_dir = (
            Path(output_dir).expanduser().resolve()
            if output_dir
            else Path(__file__).resolve().parent.parent / "output" / "tests" / resolved_fw
        )
        target_dir.mkdir(parents=True, exist_ok=True)

        for fname, content in support_files.items():
            # Don't clobber an existing user jest.config.cjs unless writing to a fresh dir
            dest = target_dir / fname
            if fname == "jest.config.cjs" and dest.exists():
                continue
            dest.write_text(content, encoding="utf-8")
            saved_files.append(str(dest))

        for item in generated:
            dest = target_dir / item.filename
            dest.write_text(item.code, encoding="utf-8")
            item.saved_path = str(dest)
            saved_files.append(str(dest))

    return GeneratedSuiteBundle(
        test_framework=resolved_fw,
        support_files=support_files,
        endpoint_tests=list(generated),
        saved_files=saved_files,
        warnings=warnings,
    )
