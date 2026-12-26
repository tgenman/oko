"""Storage dependencies point downwards. Only the owner mutates a table."""

import ast
import re
from importlib.util import resolve_name
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LAYERS = ('work', 'library', 'feeds', 'processing', 'reading')
UPPER = {'application', 'reader', 'workers', 'host', 'execution'}
TABLES = {
    'work': {'jobs', 'youtube_access'},
    'library': {'publications', 'publication_links', 'media_files'},
    'feeds': {'feeds', 'folders', 'settings', 'initial_history', 'history_members'},
}
# State is a shared key space. Restrict writes to the modules owning those keys.
STATE_WRITERS = {
    'work.source_waits',
    'work.transitions',
    'library.reader_versions',
    'reader_status',
    'feeds.source_configuration',
    'feeds.settings_repository',
    'feeds.subscriptions',
}
WRITE = re.compile(
    r'\b(?:insert\s+into|update(?!\s+(?:set|of)\b)|delete\s+from)\s+(?:only\s+)?(?:[\w"]+\.)?"?(\w+)', re.I
)


def imports(node, package):
    if isinstance(node, ast.Import):
        yield from (alias.name for alias in node.names)
    if isinstance(node, ast.ImportFrom):
        base = resolve_name('.' * node.level + (node.module or ''), package)
        for alias in node.names:
            yield base + '.' + alias.name


def test_storage_boundaries():
    violations = []
    for path in sorted((ROOT / 'oko').rglob('*.py')):
        relative = path.relative_to(ROOT)
        module = '.'.join(relative.with_suffix('').parts)
        package = '.'.join(relative.parent.parts)
        storage = module.startswith('oko.storage.')
        source = module.removeprefix('oko.storage.')
        layer = source.split('.')[0] if storage else None
        tree = ast.parse(path.read_text(), filename=str(path))
        docstrings = {
            n.body[0].value
            for n in ast.walk(tree)
            if isinstance(n, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
            and ast.get_docstring(n) is not None
        }
        for node in ast.walk(tree):
            if isinstance(node, ast.With):
                for item in node.items:
                    expr = item.context_expr
                    guard = expr.func if isinstance(expr, ast.Call) else expr
                    name = getattr(guard, 'attr', getattr(guard, 'id', None))
                    if name in {'access_lock', 'read_access', 'transaction', 'read_snapshot', 'snapshot'} and any(
                        isinstance(child, ast.Await) for child in ast.walk(node)
                    ):
                        violations.append((module, node.lineno, 'await inside ' + name))
            if storage:
                for target in imports(node, package):
                    parts = target.split('.')
                    if parts[0] != 'oko' or len(parts) < 2:
                        continue
                    if parts[1] in UPPER:
                        violations.append((module, node.lineno, target))
                    if parts[1] == 'storage' and len(parts) > 2 and module != 'oko.storage.store':
                        dependency = parts[2]
                        if (
                            dependency == 'store'
                            or dependency in LAYERS
                            and (layer not in LAYERS or LAYERS.index(dependency) > LAYERS.index(layer))
                        ):
                            violations.append((module, node.lineno, target))
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and node not in docstrings:
                for match in WRITE.finditer(node.value):
                    table = match[1].lower()
                    if table == 'state':
                        allowed = storage and source in STATE_WRITERS
                    elif table == 'oko_schema_migrations':
                        allowed = module == 'oko.storage.postgres_migrations'
                    elif table.startswith('telegram_'):
                        allowed = layer == 'feeds'
                    else:
                        allowed = table in TABLES.get(layer, set())
                    if not allowed:
                        violations.append((module, node.lineno, match[0]))
    assert not violations, '\n'.join(f'{m}:{line} {reason}' for m, line, reason in violations)
