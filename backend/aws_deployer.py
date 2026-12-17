import json
import os
import re
import shutil
import subprocess
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

REGISTRY_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "aws_deployments.json")
ECR_REPO_NAME = "autosec-cloud"
SERVICE_NAME_RE = re.compile(r"^autosec-[a-f0-9]{8}$")


def _run_cmd(cmd: List[str], input_text: Optional[str] = None) -> subprocess.CompletedProcess:
    """Execute a CLI command and return CompletedProcess with text output."""
    return subprocess.run(cmd, input=input_text, capture_output=True, text=True)


def _aws_bin() -> str:
    aws_path = shutil.which("aws")
    if not aws_path:
        raise RuntimeError("AWS CLI v2 ('aws') not found on PATH.")
    return aws_path


def _docker_bin() -> str:
    docker_path = shutil.which("docker")
    if not docker_path:
        raise RuntimeError("Docker CLI ('docker') not found on PATH.")
    return docker_path


def _load_registry() -> List[Dict[str, Any]]:
    if not os.path.exists(REGISTRY_PATH):
        return []
    try:
        with open(REGISTRY_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, list) else []
    except Exception:
        return []


def _save_registry(entries: List[Dict[str, Any]]) -> None:
    with open(REGISTRY_PATH, "w", encoding="utf-8") as f:
        json.dump(entries, f, indent=2)


def check_aws_status() -> Dict[str, Any]:
    """Check whether AWS CLI v2 is installed and authenticated via `aws sts get-caller-identity`."""
    aws_path = shutil.which("aws")
    if not aws_path:
        return {
            "aws_available": False,
            "account_id": None,
            "arn": None,
            "message": "AWS CLI v2 ('aws') not found on PATH."
        }

    proc = _run_cmd([aws_path, "sts", "get-caller-identity", "--output", "json"])
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "AWS CLI not authenticated").strip()
        return {
            "aws_available": False,
            "account_id": None,
            "arn": None,
            "message": err
        }

    try:
        identity = json.loads(proc.stdout)
        return {
            "aws_available": True,
            "account_id": identity.get("Account"),
            "arn": identity.get("Arn"),
            "message": "AWS CLI authenticated."
        }
    except json.JSONDecodeError as exc:
        return {
            "aws_available": False,
            "account_id": None,
            "arn": None,
            "message": f"Invalid JSON from AWS STS: {exc}"
        }


def _ensure_iam_role(
    aws_path: str,
    role_name: str,
    service_principal: str,
    policy_arn: str,
    logs: List[str]
) -> bool:
    """Create IAM role and attach managed policy idempotently. Returns True if newly created."""
    trust_policy = json.dumps({
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Principal": {"Service": service_principal},
                "Action": "sts:AssumeRole"
            }
        ]
    })

    created = False
    create_proc = _run_cmd([
        aws_path, "iam", "create-role",
        "--role-name", role_name,
        "--assume-role-policy-document", trust_policy,
        "--output", "json"
    ])
    if create_proc.returncode == 0:
        created = True
        logs.append(f"[AWS IAM] Created role '{role_name}' for {service_principal}.")
    else:
        err = (create_proc.stderr or create_proc.stdout or "").strip()
        if "EntityAlreadyExists" in err or "AlreadyExists" in err:
            logs.append(f"[AWS IAM] Role '{role_name}' already exists.")
        else:
            raise RuntimeError(f"Failed creating IAM role '{role_name}': {err}")

    attach_proc = _run_cmd([
        aws_path, "iam", "attach-role-policy",
        "--role-name", role_name,
        "--policy-arn", policy_arn
    ])
    if attach_proc.returncode != 0:
        err = (attach_proc.stderr or attach_proc.stdout or "").strip()
        raise RuntimeError(f"Failed attaching policy to '{role_name}': {err}")

    return created


def ensure_aws_prerequisites(region: str, account_id: str) -> List[str]:
    """
    Ensure shared ECR repository `autosec-cloud` in `region` and both global ECS Express IAM roles exist.
    Sleeps 12s if either IAM role was newly created to allow eventual consistency propagation.
    """
    aws_path = _aws_bin()
    logs: List[str] = []

    # 1. Shared ECR repository in target region
    desc_proc = _run_cmd([
        aws_path, "ecr", "describe-repositories",
        "--repository-names", ECR_REPO_NAME,
        "--region", region,
        "--output", "json"
    ])
    if desc_proc.returncode == 0:
        logs.append(f"[AWS ECR] Repository '{ECR_REPO_NAME}' exists in {region}.")
    else:
        err = (desc_proc.stderr or desc_proc.stdout or "").strip()
        if "RepositoryNotFoundException" in err or "does not exist" in err:
            create_repo = _run_cmd([
                aws_path, "ecr", "create-repository",
                "--repository-name", ECR_REPO_NAME,
                "--region", region,
                "--output", "json"
            ])
            if create_repo.returncode != 0:
                repo_err = (create_repo.stderr or create_repo.stdout or "").strip()
                raise RuntimeError(f"Failed to create ECR repository '{ECR_REPO_NAME}': {repo_err}")
            logs.append(f"[AWS ECR] Created repository '{ECR_REPO_NAME}' in {region}.")
        else:
            raise RuntimeError(f"Failed to describe ECR repository '{ECR_REPO_NAME}': {err}")

    # 2. Global IAM roles for ECS Express Mode
    created_exec = _ensure_iam_role(
        aws_path,
        "ecsTaskExecutionRole",
        "ecs-tasks.amazonaws.com",
        "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy",
        logs
    )
    created_infra = _ensure_iam_role(
        aws_path,
        "ecsInfrastructureRoleForExpressServices",
        "ecs.amazonaws.com",
        "arn:aws:iam::aws:policy/service-role/AmazonECSInfrastructureRoleforExpressGatewayServices",
        logs
    )

    if created_exec or created_infra:
        logs.append("[AWS IAM] Waiting 12s for IAM role eventual consistency propagation...")
        time.sleep(12)

    return logs


def push_image_to_ecr(local_image_tag: str, region: str, account_id: str) -> Tuple[str, List[str]]:
    """Authenticate Docker to ECR, tag local_image_tag, and push it to ECR."""
    aws_path = _aws_bin()
    docker_path = _docker_bin()
    logs: List[str] = []

    registry_host = f"{account_id}.dkr.ecr.{region}.amazonaws.com"
    ecr_image_uri = f"{registry_host}/{ECR_REPO_NAME}:{local_image_tag}"

    pw_proc = _run_cmd([aws_path, "ecr", "get-login-password", "--region", region])
    if pw_proc.returncode != 0:
        err = (pw_proc.stderr or pw_proc.stdout or "").strip()
        raise RuntimeError(f"Failed to get ECR login password: {err}")

    login_proc = _run_cmd(
        [docker_path, "login", "--username", "AWS", "--password-stdin", registry_host],
        input_text=pw_proc.stdout
    )
    if login_proc.returncode != 0:
        err = (login_proc.stderr or login_proc.stdout or "").strip()
        raise RuntimeError(f"Docker ECR login failed: {err}")
    logs.append(f"[AWS ECR] Authenticated Docker with {registry_host}.")

    tag_proc = _run_cmd([docker_path, "tag", local_image_tag, ecr_image_uri])
    if tag_proc.returncode != 0:
        err = (tag_proc.stderr or tag_proc.stdout or "").strip()
        raise RuntimeError(f"Docker tag failed: {err}")
    logs.append(f"[AWS ECR] Tagged {local_image_tag} -> {ecr_image_uri}.")

    push_proc = _run_cmd([docker_path, "push", ecr_image_uri])
    if push_proc.returncode != 0:
        err = (push_proc.stderr or push_proc.stdout or "").strip()
        raise RuntimeError(f"Docker push to ECR failed: {err}")
    logs.append(f"[AWS ECR] Pushed image to {ecr_image_uri}.")

    return ecr_image_uri, logs


def deploy_to_ecs_express(
    image_tag: str,
    ecr_image_uri: str,
    container_port: int,
    region: str,
    account_id: str,
    budget_tier: str,
    dpdp_enabled: bool
) -> Dict[str, Any]:
    """Deploy the pushed ECR image to Amazon ECS Express Mode and record it in aws_deployments.json."""
    aws_path = _aws_bin()
    logs: List[str] = []

    max_tasks_map = {"low": 1, "medium": 2, "high": 5}
    max_tasks = max_tasks_map.get((budget_tier or "medium").lower(), 2)

    primary_container = json.dumps({
        "image": ecr_image_uri,
        "containerPort": int(container_port)
    })
    scaling_target = json.dumps({
        "minTaskCount": 1,
        "maxTaskCount": max_tasks
    })
    tags = json.dumps([
        {"key": "managed_by", "value": "autosec-cloud"},
        {"key": "compliance", "value": "dpdp-ready" if dpdp_enabled else "standard"},
        {"key": "budget_tier", "value": budget_tier}
    ])

    cmd = [
        aws_path, "ecs", "create-express-gateway-service",
        "--region", region,
        "--service-name", image_tag,
        "--execution-role-arn", f"arn:aws:iam::{account_id}:role/ecsTaskExecutionRole",
        "--infrastructure-role-arn", f"arn:aws:iam::{account_id}:role/ecsInfrastructureRoleForExpressServices",
        "--primary-container", primary_container,
        "--health-check-path", "/",
        "--cpu", "256",
        "--memory", "512",
        "--scaling-target", scaling_target,
        "--tags", tags,
        "--output", "json"
    ]

    logs.append(f"[AWS ECS Express] Creating Express Gateway service '{image_tag}' in {region}...")
    proc = _run_cmd(cmd)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "create-express-gateway-service failed").strip()
        raise RuntimeError(f"ECS Express deployment failed: {err}")

    resp_json = json.loads(proc.stdout)
    service_obj = resp_json.get("service", resp_json)
    service_arn = service_obj.get("serviceArn")
    initial_status = (service_obj.get("status") or {}).get("statusCode", "PROVISIONING")

    logs.append(f"[AWS ECS Express] Service '{image_tag}' submitted ({initial_status}). ARN: {service_arn}")

    registry = [e for e in _load_registry() if e.get("service_name") != image_tag]
    registry.append({
        "service_name": image_tag,
        "service_arn": service_arn,
        "region": region,
        "ecr_image_uri": ecr_image_uri,
        "dpdp_enabled": dpdp_enabled,
        "budget_tier": budget_tier,
        "created_at": datetime.now(timezone.utc).isoformat()
    })
    _save_registry(registry)

    return {
        "service_name": image_tag,
        "service_arn": service_arn,
        "region": region,
        "ecr_image_uri": ecr_image_uri,
        "status": initial_status,
        "logs": logs
    }


def _extract_express_endpoint(service_obj: Dict[str, Any]) -> Optional[str]:
    active_configs = service_obj.get("activeConfigurations") or []
    if not active_configs:
        return None
    ingress_paths = active_configs[0].get("ingressPaths") or []
    if not ingress_paths:
        return None
    endpoint = ingress_paths[0].get("endpoint")
    if not endpoint:
        return None
    if not endpoint.startswith("http://") and not endpoint.startswith("https://"):
        endpoint = f"https://{endpoint}"
    return endpoint


def list_aws_services() -> Dict[str, Any]:
    """Describe all tracked ECS Express services and prune deleted/not-found entries."""
    aws_status = check_aws_status()
    if not aws_status["aws_available"]:
        return {
            "aws_available": False,
            "services": [],
            "message": aws_status["message"]
        }

    aws_path = _aws_bin()
    registry = _load_registry()
    updated_registry: List[Dict[str, Any]] = []
    services: List[Dict[str, Any]] = []

    for entry in registry:
        service_arn = entry.get("service_arn")
        region = entry.get("region")
        if not service_arn or not region:
            continue

        proc = _run_cmd([
            aws_path, "ecs", "describe-express-gateway-service",
            "--service-arn", service_arn,
            "--region", region,
            "--output", "json"
        ])
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()
            if "ServiceNotFoundException" in err or "not found" in err.lower() or "does not exist" in err.lower():
                continue
            updated_registry.append(entry)
            services.append({
                **entry,
                "status": "UNKNOWN",
                "endpoint": None,
                "error": err
            })
            continue

        data = json.loads(proc.stdout)
        service_obj = data.get("service", data)
        status_code = (service_obj.get("status") or {}).get("statusCode", "UNKNOWN")
        if status_code == "INACTIVE":
            continue

        endpoint = _extract_express_endpoint(service_obj)
        updated_registry.append(entry)
        services.append({
            **entry,
            "status": status_code,
            "endpoint": endpoint
        })

    if len(updated_registry) != len(registry):
        _save_registry(updated_registry)

    return {
        "aws_available": True,
        "account_id": aws_status["account_id"],
        "services": services,
        "message": f"Found {len(services)} AWS ECS Express service(s)."
    }


def delete_aws_service(service_name: str) -> Dict[str, Any]:
    """Validate service_name (^autosec-[a-f0-9]{8}$), delete the ECS Express service, and update registry."""
    if not SERVICE_NAME_RE.match(service_name or ""):
        raise ValueError("Invalid service name. Must match '^autosec-[a-f0-9]{8}$'.")

    aws_path = _aws_bin()
    registry = _load_registry()
    target = next((e for e in registry if e.get("service_name") == service_name), None)
    if not target:
        raise LookupError(f"Service '{service_name}' not found in local AWS deployments registry.")

    service_arn = target["service_arn"]
    region = target["region"]

    proc = _run_cmd([
        aws_path, "ecs", "delete-express-gateway-service",
        "--service-arn", service_arn,
        "--region", region,
        "--output", "json"
    ])
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "delete-express-gateway-service failed").strip()
        if "ServiceNotFoundException" not in err and "not found" not in err.lower():
            raise RuntimeError(f"Failed to delete AWS service '{service_name}': {err}")

    remaining = [e for e in registry if e.get("service_name") != service_name]
    _save_registry(remaining)

    return {
        "success": True,
        "service_name": service_name,
        "service_arn": service_arn,
        "region": region,
        "message": f"AWS ECS Express service '{service_name}' deletion initiated."
    }
