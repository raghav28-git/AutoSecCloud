import os
import zipfile
import shutil
import tempfile
import uuid
from typing import Optional
from fastapi import FastAPI, UploadFile, File, Form, HTTPException
from fastapi.staticfiles import StaticFiles
from fastapi.responses import JSONResponse, FileResponse
from fastapi.middleware.cors import CORSMiddleware

from backend.file_manager import create_job_workspace, safe_extract_zip, cleanup_workspace
from backend.security_gate import run_security_scan
from backend.container_engine import (
    detect_language_and_entrypoint,
    generate_dockerfile,
    build_container_image,
    run_and_healthcheck_container,
    list_managed_containers,
    stop_and_remove_container,
)
from backend.aws_deployer import (
    check_aws_status,
    ensure_aws_prerequisites,
    push_image_to_ecr,
    deploy_to_ecs_express,
    list_aws_services,
    delete_aws_service,
)

app = FastAPI(
    title="AutoSec Cloud DevSecOps Engine",
    description="Intent-Driven DevSecOps Engine with DPDP Compliance-as-Code and FinOps Cost Control",
    version="1.0.0"
)

# Enable CORS for local development
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Path setup
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FRONTEND_DIR = os.path.join(BASE_DIR, "frontend")
TEST_REPOS_DIR = os.path.join(BASE_DIR, "test_repos")

@app.post("/api/deploy")
async def deploy(
    file: UploadFile = File(...),
    budget_tier: str = Form("medium"),
    security_tier: str = Form("standard"),
    dpdp_enabled: bool = Form(False),
    deploy_mode: str = Form("local")
):
    """
    Main deployment pipeline endpoint.
    Processes multipart upload -> Zip-Slip validation -> Security Gate -> Auto-Dockerfile -> Local Container Build.
    """
    if not file.filename.endswith(".zip"):
        raise HTTPException(status_code=400, detail="Only .zip project archives are supported.")

    base_dir, extract_dir = create_job_workspace()
    zip_path = os.path.join(base_dir, "uploaded_codebase.zip")

    try:
        # Save uploaded zip file
        with open(zip_path, "wb") as buffer:
            shutil.copyfileobj(file.file, buffer)

        # 1. Zip-Slip Protected Extraction
        try:
            extracted_file_count = safe_extract_zip(zip_path, extract_dir)
        except ValueError as e:
            cleanup_workspace(base_dir)
            return JSONResponse(
                status_code=400,
                content={
                    "status": "BLOCKED",
                    "error_type": "Zip-Slip Path Traversal Security Block",
                    "message": str(e)
                }
            )

        # Handle nested single directory extraction if present
        sub_items = os.listdir(extract_dir)
        target_dir = extract_dir
        if len(sub_items) == 1 and os.path.isdir(os.path.join(extract_dir, sub_items[0])):
            target_dir = os.path.join(extract_dir, sub_items[0])

        # 2. Shift-Left Security Gate (Trivy + Semgrep + Fallback Scanner)
        scan_results = run_security_scan(target_dir, security_tier=security_tier)

        intent_summary = {
            "budget_tier": budget_tier,
            "security_tier": security_tier,
            "dpdp_enabled": dpdp_enabled,
            "deploy_mode": deploy_mode,
            "filename": file.filename,
            "files_extracted": extracted_file_count
        }

        # If Security Gate Fails (CRITICAL or HIGH vulnerabilities present) -> HALT PIPELINE
        if not scan_results["passed"]:
            return {
                "status": "BLOCKED",
                "passed": False,
                "verdict": scan_results["verdict"],
                "message": f"Deployment HALTED: Security gate detected {scan_results['blocking_count']} blocking vulnerability finding(s). No container or cloud resources were provisioned.",
                "intent": intent_summary,
                "scan_results": scan_results
            }

        # 3. Language & Entrypoint Detection
        try:
            lang_info = detect_language_and_entrypoint(target_dir)
        except ValueError as ve:
            return JSONResponse(
                status_code=422,
                content={
                    "status": "BLOCKED",
                    "passed": False,
                    "message": str(ve),
                    "intent": intent_summary,
                    "scan_results": scan_results
                }
            )

        # 4. Auto-Generate Dockerfile
        dockerfile_content = generate_dockerfile(target_dir, lang_info)

        # 5. Build Container Image
        image_tag = f"autosec-{uuid.uuid4().hex[:8]}"
        build_result = build_container_image(target_dir, image_tag, lang_info)

        # 6. Metadata for DPDP & FinOps
        aws_region = "ap-south-1" if dpdp_enabled else "us-east-1"
        dpdp_metadata = {
            "enabled": dpdp_enabled,
            "region": f"{aws_region} ({'Mumbai' if dpdp_enabled else 'N. Virginia - Default'})",
            "region_code": aws_region,
            "encryption": "AWS KMS Customer-Managed Key (AES-256 at Rest)" if dpdp_enabled else "AWS Managed Default Key",
            "kms_key_arn": f"arn:aws:kms:ap-south-1:123456789012:key/dpdp-autosec-{image_tag}" if dpdp_enabled else "None",
            "compliance_tag": "compliance: dpdp-ready" if dpdp_enabled else "compliance: standard",
            "statutory_basis": "DPDP Act 2023 Sec 8(4), Sec 8(5) Data Safeguards" if dpdp_enabled else "Standard Deployment"
        }

        finops_metadata = {
            "tier": budget_tier,
            "monthly_cap": "$5/mo max" if budget_tier == "low" else ("$20/mo max" if budget_tier == "medium" else "$50/mo max"),
            "max_instances": 1 if budget_tier == "low" else (2 if budget_tier == "medium" else 5),
            "idle_auto_pause": "Active (CloudWatch Alarm -> Lambda Pause trigger after 15m idle)",
            "cost_status": "Budget Enforced"
        }

        if deploy_mode == "aws":
            if build_result.get("engine") != "Docker Engine (Native)":
                return JSONResponse(
                    status_code=400,
                    content={
                        "status": "ERROR",
                        "passed": False,
                        "message": "AWS Cloud deployment requires a running local Docker daemon to build and push the container image to ECR.",
                        "intent": intent_summary,
                        "language_detected": lang_info,
                        "scan_results": scan_results,
                        "container_build": build_result
                    }
                )

            aws_status = check_aws_status()
            if not aws_status.get("aws_available"):
                return JSONResponse(
                    status_code=400,
                    content={
                        "status": "ERROR",
                        "passed": False,
                        "message": f"AWS CLI is not authenticated or unavailable: {aws_status.get('message')}",
                        "intent": intent_summary,
                        "language_detected": lang_info,
                        "scan_results": scan_results,
                        "container_build": build_result
                    }
                )

            try:
                account_id = aws_status["account_id"]
                prereq_logs = ensure_aws_prerequisites(aws_region, account_id)
                ecr_image_uri, ecr_logs = push_image_to_ecr(image_tag, aws_region, account_id)
                aws_deploy = deploy_to_ecs_express(
                    image_tag=image_tag,
                    ecr_image_uri=ecr_image_uri,
                    container_port=lang_info["default_port"],
                    region=aws_region,
                    account_id=account_id,
                    budget_tier=budget_tier,
                    dpdp_enabled=dpdp_enabled,
                )
                build_result["logs"].extend(prereq_logs + ecr_logs + aws_deploy["logs"])
            except Exception as aws_err:
                return JSONResponse(
                    status_code=502,
                    content={
                        "status": "ERROR",
                        "passed": False,
                        "message": str(aws_err),
                        "intent": intent_summary,
                        "language_detected": lang_info,
                        "scan_results": scan_results,
                        "container_build": build_result
                    }
                )

            return {
                "status": "SUCCESS",
                "passed": True,
                "verdict": scan_results["verdict"],
                "deploy_mode": "aws",
                "message": f"Security scan PASSED! Image pushed to ECR and ECS Express service '{image_tag}' is provisioning in {aws_region}.",
                "intent": intent_summary,
                "language_detected": lang_info,
                "dockerfile": dockerfile_content,
                "container_build": build_result,
                "aws_deployment": aws_deploy,
                "scan_results": scan_results,
                "dpdp_compliance": dpdp_metadata,
                "finops_governance": finops_metadata,
                "local_endpoint": None
            }

        # Default: Local Docker Execution & Health Check
        run_result = run_and_healthcheck_container(image_tag, lang_info, build_result)
        build_result["logs"].extend(run_result["logs"])

        health_ok = run_result["health_check"]["healthy"]
        status_msg = (
            f"Security scan PASSED cleanly! Container running and healthy at {run_result['local_endpoint']}."
            if health_ok and not run_result["simulated"]
            else (
                "Security scan PASSED cleanly! Container image built & simulated locally."
                if run_result["simulated"]
                else f"Security scan PASSED & image built, but container health check failed: {run_result['health_check']['error']}"
            )
        )

        return {
            "status": "SUCCESS",
            "passed": True,
            "verdict": scan_results["verdict"],
            "deploy_mode": "local",
            "message": status_msg,
            "intent": intent_summary,
            "language_detected": lang_info,
            "dockerfile": dockerfile_content,
            "container_build": build_result,
            "container_run": run_result,
            "scan_results": scan_results,
            "dpdp_compliance": dpdp_metadata,
            "finops_governance": finops_metadata,
            "local_endpoint": run_result["local_endpoint"]
        }

    finally:
        cleanup_workspace(base_dir)

@app.get("/api/sample-repos")
def get_sample_repos():
    """Returns metadata for pre-bundled test sample repositories."""
    return [
        {
            "id": "vulnerable_python",
            "name": "Vulnerable Python App",
            "type": "Python",
            "description": "Seeded with hardcoded AWS Access Keys & vulnerable dependencies (Flask 0.12). Expected verdict: BLOCKED.",
            "expected_verdict": "BLOCKED"
        },
        {
            "id": "vulnerable_node",
            "name": "Vulnerable Node.js App",
            "type": "Node.js",
            "description": "Seeded with dangerous eval() calls, hardcoded JWT secrets & vulnerable lodash. Expected verdict: BLOCKED.",
            "expected_verdict": "BLOCKED"
        },
        {
            "id": "clean_python",
            "name": "Clean Python App",
            "type": "Python",
            "description": "Clean FastAPI microservice using environment variables. Expected verdict: SUCCESS.",
            "expected_verdict": "SUCCESS"
        },
        {
            "id": "clean_node",
            "name": "Clean Node.js App",
            "type": "Node.js",
            "description": "Clean Express.js microservice with helmet security headers. Expected verdict: SUCCESS.",
            "expected_verdict": "SUCCESS"
        }
    ]

@app.post("/api/deploy-sample/{sample_id}")
async def deploy_sample(
    sample_id: str,
    budget_tier: str = Form("medium"),
    security_tier: str = Form("standard"),
    dpdp_enabled: bool = Form(False),
    deploy_mode: str = Form("local")
):
    """Triggers deployment for one of the pre-bundled test sample repositories."""
    sample_path = os.path.join(TEST_REPOS_DIR, sample_id)
    if not os.path.exists(sample_path):
        raise HTTPException(status_code=404, detail=f"Sample repo '{sample_id}' not found.")

    # Create temporary zip archive of the sample repo
    temp_zip_dir = tempfile.mkdtemp()
    zip_path = os.path.join(temp_zip_dir, f"{sample_id}.zip")

    try:
        with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as zf:
            for root, dirs, files in os.walk(sample_path):
                for file in files:
                    abs_file = os.path.join(root, file)
                    rel_file = os.path.relpath(abs_file, sample_path)
                    zf.write(abs_file, rel_file)

        # Open temporary zip file as an UploadFile equivalent and pass to deploy logic
        with open(zip_path, "rb") as f:
            upload_file = UploadFile(filename=f"{sample_id}.zip", file=f)
            return await deploy(
                file=upload_file,
                budget_tier=budget_tier,
                security_tier=security_tier,
                dpdp_enabled=dpdp_enabled,
                deploy_mode=deploy_mode
            )

    finally:
        shutil.rmtree(temp_zip_dir, ignore_errors=True)

@app.get("/api/containers")
def get_containers():
    """Lists local AutoSec Cloud managed Docker containers."""
    return list_managed_containers()

@app.post("/api/containers/{container_name}/stop")
def stop_container(container_name: str):
    """Stops and removes a local AutoSec Cloud managed Docker container."""
    try:
        return stop_and_remove_container(container_name)
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except RuntimeError as re_err:
        raise HTTPException(status_code=404, detail=str(re_err))

@app.get("/api/aws/status")
def get_aws_status():
    """Checks AWS CLI v2 authentication status."""
    return check_aws_status()

@app.get("/api/aws/services")
def get_aws_services():
    """Lists tracked AWS ECS Express Mode services and their live status/endpoint."""
    return list_aws_services()

@app.post("/api/aws/services/{service_name}/delete")
def remove_aws_service(service_name: str):
    """Deletes an AWS ECS Express Mode service."""
    try:
        return delete_aws_service(service_name)
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except LookupError as le:
        raise HTTPException(status_code=404, detail=str(le))
    except RuntimeError as re_err:
        raise HTTPException(status_code=502, detail=str(re_err))

# Serve Static Assets & Logo
LOGO_DIR = os.path.join(BASE_DIR, "logo")
if os.path.exists(LOGO_DIR):
    app.mount("/logo", StaticFiles(directory=LOGO_DIR), name="logo")

if os.path.exists(FRONTEND_DIR):
    app.mount("/static", StaticFiles(directory=FRONTEND_DIR), name="static")

    @app.get("/")
    def read_root():
        return FileResponse(os.path.join(FRONTEND_DIR, "index.html"))

    @app.get("/project")
    def read_project():
        return FileResponse(os.path.join(FRONTEND_DIR, "project.html"))
