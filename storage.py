"""Shared ComfyUI output layout for MV and talking projects."""
from pathlib import Path
from urllib.parse import urlsplit

MV_PREFIX = 'H3LongVideo/MV'
TALKING_PREFIX = 'H3LongVideo/口播'


def output_path(prefix):
    import folder_paths
    return Path(folder_paths.get_output_directory())/prefix


def ensure_layout(prefix, output=None):
    bucket = Path(output)/prefix if output is not None else output_path(prefix)
    for name in ('projects', 'final_videos', 'logs'):
        (bucket/name).mkdir(parents=True, exist_ok=True)
    return bucket


def project_roots(projects):
    """Prefer the new bucket while reading existing pre-upgrade projects in place."""
    projects = Path(projects).resolve()
    roots = [projects]
    if projects.name == 'projects' and projects.parent.parent.name == 'H3LongVideo':
        if projects.parent.name == 'MV':
            roots.append(projects.parent.parent/'projects')
        elif projects.parent.name == '口播':
            roots.append(projects.parents[2]/'H3TalkingRH/projects')
    return tuple(roots)


def project_plans(projects):
    seen = set()
    for root in project_roots(projects):
        for file in root.glob('*/state/segments.json'):
            pid = file.parent.parent.name
            if pid not in seen:
                seen.add(pid)
                yield file


def final_file(projects, path):
    raw = Path(path)
    resolved = raw.resolve()
    roots = project_roots(projects)
    if any(resolved.is_relative_to(root.parent/'final_videos') for root in roots):
        return resolved
    if raw.is_absolute() and '..' not in raw.parts and raw.parent.name == 'final_videos' and raw.name:
        for root in roots:
            folder = (root.parent/'final_videos').resolve()
            candidate = (folder/raw.name).resolve()
            if candidate.is_relative_to(folder) and candidate.is_file():
                return candidate
    raise ValueError('成片文件不属于此插件的保存目录。')


def comfy_output(projects):
    """Resolve preview URLs from a project root, including legacy test roots."""
    projects = Path(projects)
    if projects.parent.parent.name == 'H3LongVideo' and projects.parent.name in ('MV', '口播'):
        return projects.parents[2]
    return projects.parents[1]


def _http_authority(url):
    try:
        parts = urlsplit(url)
        if (parts.scheme not in ('http', 'https') or not parts.hostname or parts.username is not None
                or parts.path not in ('', '/') or parts.query or parts.fragment):
            return None
        port = parts.port
        return parts.scheme, parts.hostname, port if port is not None else (443 if parts.scheme == 'https' else 80)
    except ValueError:
        return None


def validate_write_request(request, *, multipart=False):
    if request.method != 'POST':
        return
    expected = 'multipart/form-data' if multipart else 'application/json'
    if request.content_type != expected:
        raise ValueError(f'请求须使用 {expected}。')
    origin = request.headers.get('Origin')
    if origin is not None:
        public = _http_authority(origin)
        # The first forwarded host is the public authority before proxy rewrites.
        forwarded = request.headers.get('X-Forwarded-Host', '').partition(',')[0].strip()
        if public and any(_http_authority(f'{public[0]}://{host}') == public
                          for host in (request.host, forwarded) if host):
            return
        raise ValueError('请从当前 ComfyUI 页面执行此操作。')
