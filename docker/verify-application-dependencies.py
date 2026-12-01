"""离线核对复用镜像的依赖契约，禁止隐式升级依赖。"""
import sys
import tomllib
from pathlib import Path

if sys.version_info[:2] != (3, 12):
    raise SystemExit('Application base must use Python 3.12.')
try:
    current = tomllib.loads(sys.stdin.read().lstrip('\ufeff'))
    saved = tomllib.loads(Path('/app/pyproject.toml').read_text(encoding='utf-8'))
except (OSError, ValueError):
    raise SystemExit('Application dependency metadata is unavailable.')
for section, key in (('build-system', 'requires'), ('project', 'dependencies'), ('project', 'requires-python')):
    expected = current.get(section, {}).get(key)
    actual = saved.get(section, {}).get(key)
    if expected is None or actual != expected:
        raise SystemExit('Application dependency contract changed; explicit rebuild required.')
print('Application dependency contract verified; code update will use no network.')
