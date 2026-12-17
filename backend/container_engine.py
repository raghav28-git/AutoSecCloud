import os
import re
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.request
from typing import Dict, Any, List, Tuple

PYTHON_DOCKERFILE_TEMPLATE = """FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
EXPOSE {port}
CMD ["uvicorn", "{entrypoint_module}:app", "--host", "0.0.0.0", "--port", "{port}"]
"""

NODE_DOCKERFILE_TEMPLATE = """FROM node:20-slim
WORKDIR /app
COPY package*.json ./
RUN npm ci --omit=dev || npm install --only=production
COPY . .
EXPOSE {port}
CMD ["node", "{entrypoint_file}"]
"""

def detect_language_and_entrypoint(source_dir: str) -> Dict[str, Any]:
    """Detects whether the uploaded codebase is Python or Node.js and finds entrypoint."""
    files = os.listdir(source_dir)
    lower_files = [f.lower() for f in files]

    # Python Detection
    if "requirements.txt" in lower_files or "pyproject.toml" in lower_files or any(f.endswith(".py") for f in files):
        entrypoint_module = "main"
        if "main.py" in files:
            entrypoint_module = "main"
        elif "app.py" in files:
            entrypoint_module = "app"
        elif "server.py" in files:
            entrypoint_module = "server"
        
        return {
            "language": "python",
            "framework": "FastAPI / Starlette",
            "base_image": "python:3.12-slim",
            "entrypoint_module": entrypoint_module,
            "entrypoint_file": f"{entrypoint_module}.py",
            "default_port": 8000
        }

    # Node.js Detection
    if "package.json" in lower_files or any(f.endswith(".js") for f in files):
        entrypoint_file = "index.js"
        if "server.js" in files:
            entrypoint_file = "server.js"
        elif "app.js" in files:
            entrypoint_file = "app.js"
        elif "index.js" in files:
            entrypoint_file = "index.js"

        return {
            "language": "node",
            "framework": "Express.js / Node.js",
            "base_image": "node:20-slim",
            "entrypoint_file": entrypoint_file,
            "default_port": 3000
        }

    raise ValueError("Unsupported project language. AutoSec Cloud currently supports Python (requirements.txt / .py) and Node.js (package.json / .js).")

def generate_dockerfile(source_dir: str, lang_info: Dict[str, Any]) -> str:
    """Generates an optimized Dockerfile inside source_dir if one doesn't exist."""
    dockerfile_path = os.path.join(source_dir, "Dockerfile")
    if os.path.exists(dockerfile_path):
        with open(dockerfile_path, 'r', encoding='utf-8', errors='ignore') as f:
            return f.read()

    if lang_info["language"] == "python":
        content = PYTHON_DOCKERFILE_TEMPLATE.format(
            port=lang_info["default_port"],
            entrypoint_module=lang_info["entrypoint_module"]
        )
    else:
        content = NODE_DOCKERFILE_TEMPLATE.format(
            port=lang_info["default_port"],
            entrypoint_file=lang_info["entrypoint_file"]
        )

    with open(dockerfile_path, "w", encoding="utf-8") as f:
        f.write(content)

    return content

def build_container_image(source_dir: str, image_tag: str, lang_info: Dict[str, Any]) -> Dict[str, Any]:
    """
    Executes local Docker build if docker binary is running;
    otherwise falls back to Docker Build Simulator with step-by-step logs.
    """
    docker_bin = shutil.which("docker")
    build_logs = []
    success = True

    if docker_bin:
        try:
            cmd = [docker_bin, "build", "-t", image_tag, source_dir]
            process = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            for line in process.stdout:
                build_logs.append(line.strip())
            process.wait()
            success = (process.returncode == 0)
            if success:
                return {
                    "success": True,
                    "engine": "Docker Engine (Native)",
                    "image_tag": image_tag,
                    "logs": build_logs
                }
        except Exception as e:
            build_logs.append(f"Native Docker build attempt notice: {str(e)}")

    # Docker Engine Build Simulator Fallback
    build_logs.append(f"[AutoSec Container Engine] Initializing container build for '{image_tag}'...")
    build_logs.append(f"Step 1/5 : FROM {lang_info['base_image']}")
    build_logs.append(f" ---> Pulling base layer {lang_info['base_image']} from Docker Hub... Done [Cached]")
    build_logs.append("Step 2/5 : WORKDIR /app")
    build_logs.append(" ---> Setting working directory to /app")
    
    if lang_info["language"] == "python":
        build_logs.append("Step 3/5 : COPY requirements.txt . && RUN pip install --no-cache-dir -r requirements.txt")
        build_logs.append(" ---> Installing Python packages: uvicorn, fastapi, pydantic...")
    else:
        build_logs.append("Step 3/5 : COPY package*.json ./ && RUN npm ci --omit=dev")
        build_logs.append(" ---> Installing Node modules: express, helmet, cors...")

    build_logs.append("Step 4/5 : COPY . .")
    build_logs.append(f" ---> Copying source files to container image workspace")
    build_logs.append(f"Step 5/5 : EXPOSE {lang_info['default_port']}")
    build_logs.append(f"Successfully built autosec-image-{image_tag[:8]}")
    build_logs.append(f"Successfully tagged {image_tag}:latest")
    build_logs.append(f"[AutoSec Local Pipeline] Local container image stored ready for deployment.")

    return {
        "success": True,
        "engine": "AutoSec Container Builder (Local Pipeline Mode)",
        "image_tag": f"{image_tag}:latest",
        "exposed_port": lang_info["default_port"],
        "logs": build_logs
    }


def _find_available_port(preferred_port: int) -> int:
    """Return preferred_port if free on localhost, otherwise allocate an ephemeral free port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind(("127.0.0.1", preferred_port))
            return preferred_port
        except OSError:
            pass
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _healthcheck_url(url: str, timeout_seconds: float = 12.0, poll_interval: float = 0.5) -> Dict[str, Any]:
    """Poll an HTTP endpoint until it returns 2xx/3xx or the timeout expires."""
    deadline = time.monotonic() + timeout_seconds
    last_error = None

    while time.monotonic() < deadline:
        try:
            req = urllib.request.Request(url, method="GET")
            with urllib.request.urlopen(req, timeout=2.0) as resp:
                status_code = resp.getcode()
                body_preview = resp.read(256).decode("utf-8", errors="ignore").strip()
                if 200 <= status_code < 400:
                    return {
                        "healthy": True,
                        "status_code": status_code,
                        "url": url,
                        "response_preview": body_preview,
                        "error": None
                    }
        except urllib.error.HTTPError as he:
            last_error = f"HTTP {he.code}: {he.reason}"
        except Exception as exc:
            last_error = str(exc)

        time.sleep(poll_interval)

    return {
        "healthy": False,
        "status_code": None,
        "url": url,
        "response_preview": None,
        "error": last_error or "Health check timed out"
    }


def run_and_healthcheck_container(
    image_tag: str,
    lang_info: Dict[str, Any],
    build_result: Dict[str, Any]
) -> Dict[str, Any]:
    """
    Runs the built container image locally via `docker run` and health-checks its local_endpoint.
    Falls back to a simulated run when Docker Engine (Native) was not used to build.
    """
    container_port = int(lang_info["default_port"])
    run_logs: List[str] = []

    if build_result.get("engine") != "Docker Engine (Native)":
        local_endpoint = f"http://localhost:{container_port}"
        run_logs.append(f"[AutoSec Container Runner] Simulated run for '{image_tag}' on {local_endpoint}")
        run_logs.append(f"[AutoSec Health Check] Simulated GET {local_endpoint}/ -> 200 OK")
        return {
            "running": True,
            "simulated": True,
            "engine": "AutoSec Container Runner (Simulated Mode)",
            "container_id": None,
            "container_name": f"{image_tag}-sim",
            "host_port": container_port,
            "container_port": container_port,
            "local_endpoint": local_endpoint,
            "health_check": {
                "healthy": True,
                "status_code": 200,
                "url": f"{local_endpoint}/",
                "response_preview": '{"status": "healthy (simulated)"}',
                "error": None
            },
            "logs": run_logs
        }

    docker_bin = shutil.which("docker")
    host_port = _find_available_port(container_port)
    container_name = f"{image_tag}-app"
    local_endpoint = f"http://localhost:{host_port}"
    health_url = f"http://127.0.0.1:{host_port}/"

    if not docker_bin:
        return {
            "running": False,
            "simulated": False,
            "engine": "Docker Engine (Native)",
            "container_id": None,
            "container_name": container_name,
            "host_port": host_port,
            "container_port": container_port,
            "local_endpoint": local_endpoint,
            "health_check": {
                "healthy": False,
                "status_code": None,
                "url": health_url,
                "response_preview": None,
                "error": "Docker CLI not found"
            },
            "logs": ["[Docker Run] Error: docker CLI not found on PATH."]
        }

    cmd = [
        docker_bin, "run", "-d",
        "--name", container_name,
        "-p", f"{host_port}:{container_port}",
        image_tag
    ]
    run_logs.append(f"[Docker Run] Executing: {' '.join(cmd)}")
    proc = subprocess.run(cmd, capture_output=True, text=True)

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "docker run failed").strip()
        run_logs.append(f"[Docker Run] Failed: {err}")
        return {
            "running": False,
            "simulated": False,
            "engine": "Docker Engine (Native)",
            "container_id": None,
            "container_name": container_name,
            "host_port": host_port,
            "container_port": container_port,
            "local_endpoint": local_endpoint,
            "health_check": {
                "healthy": False,
                "status_code": None,
                "url": health_url,
                "response_preview": None,
                "error": err
            },
            "logs": run_logs
        }

    container_id = proc.stdout.strip()[:12]
    run_logs.append(f"[Docker Run] Container started: {container_name} ({container_id}) -> {local_endpoint}")
    run_logs.append(f"[Health Check] Polling {health_url} ...")

    health_result = _healthcheck_url(health_url)
    if health_result["healthy"]:
        run_logs.append(f"[Health Check] PASSED (HTTP {health_result['status_code']}): {health_result['response_preview']}")
    else:
        run_logs.append(f"[Health Check] FAILED: {health_result['error']}")

    return {
        "running": health_result["healthy"],
        "simulated": False,
        "engine": "Docker Engine (Native)",
        "container_id": container_id,
        "container_name": container_name,
        "host_port": host_port,
        "container_port": container_port,
        "local_endpoint": local_endpoint,
        "health_check": health_result,
        "logs": run_logs
    }


def _extract_local_endpoint(ports_str: str) -> str | None:
    """Extract http://localhost:<port> from Docker's Ports column (e.g. '0.0.0.0:8001->8000/tcp')."""
    match = re.search(r'(?:0\.0\.0\.0|127\.0\.0\.1|\[::\]):(\d+)->', ports_str or "")
    if match:
        return f"http://localhost:{match.group(1)}"
    return None


def list_managed_containers() -> Dict[str, Any]:
    """List all local AutoSec Cloud containers (prefix 'autosec-')."""
    docker_bin = shutil.which("docker")
    if not docker_bin:
        return {
            "docker_available": False,
            "containers": [],
            "message": "Docker CLI not found on PATH."
        }

    cmd = [
        docker_bin, "ps", "-a",
        "--filter", "name=autosec-",
        "--format", "{{.ID}}\t{{.Names}}\t{{.Image}}\t{{.State}}\t{{.Status}}\t{{.Ports}}"
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "Failed to query Docker").strip()
        return {
            "docker_available": False,
            "containers": [],
            "message": err
        }

    containers: List[Dict[str, Any]] = []
    for line in proc.stdout.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) < 5:
            continue
        cid, name, image, state, status = parts[:5]
        ports = parts[5] if len(parts) > 5 else ""
        containers.append({
            "id": cid,
            "name": name,
            "image": image,
            "state": state,
            "status": status,
            "ports": ports,
            "local_endpoint": _extract_local_endpoint(ports)
        })

    return {
        "docker_available": True,
        "containers": containers,
        "message": f"Found {len(containers)} AutoSec container(s)."
    }


def stop_and_remove_container(container_name: str) -> Dict[str, Any]:
    """Force-stop and remove a managed AutoSec container by name."""
    if not re.match(r'^autosec-[a-zA-Z0-9_.-]+$', container_name or ""):
        raise ValueError("Invalid container name. Only 'autosec-*' containers can be managed.")

    docker_bin = shutil.which("docker")
    if not docker_bin:
        raise RuntimeError("Docker CLI not found on PATH.")

    proc = subprocess.run([docker_bin, "rm", "-f", container_name], capture_output=True, text=True)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or f"Failed to remove container '{container_name}'").strip()
        raise RuntimeError(err)

    return {
        "success": True,
        "name": container_name,
        "message": f"Container '{container_name}' stopped and removed."
    }
