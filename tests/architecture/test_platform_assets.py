from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def read(path: str) -> str:
    return (ROOT / path).read_text()


def test_nginx_load_balancer_controls() -> None:
    nginx = read("infra/docker/nginx/default.conf.template")

    for expected in [
        "proxy_set_header X-Request-ID",
        "proxy_set_header X-Correlation-ID",
        "limit_req_zone",
        "client_max_body_size 10m",
        "proxy_read_timeout",
        "X-Content-Type-Options",
        "Content-Security-Policy",
        "location /health",
        "location /ready",
        # Rate-limited requests are 429 with Retry-After, not nginx's default 503.
        "limit_req_status 429",
        'add_header Retry-After "1" always',
        'add_header Retry-After "60" always',
    ]:
        assert expected in nginx


def test_nginx_counts_the_429s_it_answers_itself() -> None:
    template = read("infra/docker/nginx/default.conf.template")
    main = read("infra/docker/nginx/nginx.conf")
    script = read("infra/docker/nginx/edge_metrics.js")
    compose = read("infra/docker/docker-compose.yml")
    prometheus = read("observability/prometheus/prometheus.yml")

    assert "load_module modules/ngx_http_js_module.so;" in main
    assert "js_shared_dict_zone zone=edge_metrics" in template
    assert "js_content edge.apiRateLimited;" in template
    assert "js_content edge.authRateLimited;" in template
    assert "listen 9113;" in template
    assert "securedox_edge_rate_limited_total" in script
    assert "./nginx/nginx.conf:/etc/nginx/nginx.conf:ro" in compose
    assert "./nginx/edge_metrics.js:/etc/nginx/njs/edge_metrics.js:ro" in compose
    assert '"9113:' not in compose, "edge metrics must stay on the internal network"
    assert 'targets: ["nginx:9113"]' in prometheus


def test_web_image_serves_a_build_not_the_dev_server() -> None:
    dockerfile = read("apps/web/Dockerfile")
    compose = read("infra/docker/docker-compose.yml")
    web = compose.split("\n  web:\n", 1)[1].split("\n\n  ", 1)[0]

    assert "npm run dev" not in dockerfile.split("FROM nginxinc", 1)[1]
    assert "RUN npm run build" in dockerfile
    assert "FROM nginxinc/nginx-unprivileged" in dockerfile
    assert "read_only: true" in web
    assert "/healthz" in web
    # The API URL is read at start, so the value must not become script.
    assert "*[!A-Za-z0-9:/._-]*" in read("infra/docker/web/40-runtime-config.sh")
    assert "**/node_modules" in read(".dockerignore")


def test_nginx_runs_unprivileged_and_is_health_checked() -> None:
    compose = read("infra/docker/docker-compose.yml")
    nginx = compose.split("\n  nginx:\n", 1)[1].split("\n\n  ", 1)[0]

    assert "dockerfile: infra/docker/nginx/Dockerfile" in nginx
    assert "FROM nginxinc/nginx-unprivileged" in read("infra/docker/nginx/Dockerfile")
    assert 'cap_drop: ["ALL"]' in nginx
    assert "cap_add" not in nginx, "the unprivileged image needs no capabilities"
    assert "healthcheck:" in nginx, "without it, compose --wait accepts a crash-looping nginx"


def test_nginx_looks_up_upstreams_at_run_time() -> None:
    """A name read only at start crash-looped nginx while the API was down and
    sent every request to a replaced container's old address (all 502)."""
    template = read("infra/docker/nginx/default.conf.template")
    compose = read("infra/docker/docker-compose.yml")
    nginx = compose.split("\n  nginx:\n", 1)[1].split("\n\n  ", 1)[0]

    assert "resolver ${NGINX_LOCAL_RESOLVERS}" in template
    for upstream in ("api:8000", "web:3000"):
        assert f"server {upstream} resolve" in template, upstream
    assert template.count("zone securedox_") == 2, "`resolve` needs a shared zone"
    # The keepalive pool stays: without it tail latency doubled (measured).
    assert "keepalive 32;" in template
    # A dead replica's address never answers: fail fast, try the next one.
    assert template.count("proxy_connect_timeout 2s;") == 2
    assert template.count("proxy_next_upstream_tries 3;") == 2
    assert 'NGINX_ENTRYPOINT_LOCAL_RESOLVERS: "1"' in nginx
    assert "LOCAL_RESOLVERS" in nginx.split("NGINX_ENVSUBST_FILTER:", 1)[1].splitlines()[0]


def test_shipped_images_pin_their_base_by_digest() -> None:
    """A tag can move under a scan result; a digest cannot."""
    for path in ("apps/web/Dockerfile", "infra/docker/nginx/Dockerfile"):
        bases = [line for line in read(path).splitlines() if line.startswith("FROM nginxinc/")]
        assert bases, path
        assert all("@sha256:" in line for line in bases), path


def test_the_image_scan_covers_the_edge_proxy() -> None:
    scan = read("scripts/scan-container.sh")
    assert "securedox/edge:local" in scan
    assert "build api worker web nginx" in scan


def test_docker_compose_hardening_controls() -> None:
    compose = read("infra/docker/docker-compose.yml")

    for expected in [
        "no-new-privileges:true",
        "cap_drop",
        "read_only: true",
        "healthcheck",
        "networks:",
        "prometheus:",
        "grafana:",
    ]:
        assert expected in compose


def test_terraform_has_modules_environments_variables_and_outputs() -> None:
    required = [
        "infra/terraform/modules/securedox_stack/main.tf",
        "infra/terraform/modules/securedox_stack/variables.tf",
        "infra/terraform/modules/securedox_stack/outputs.tf",
        "infra/terraform/envs/local/main.tf",
        "infra/terraform/envs/staging/main.tf",
    ]

    for path in required:
        assert (ROOT / path).exists()

    assert 'source = "../../modules/securedox_stack"' in read("infra/terraform/envs/local/main.tf")
    assert "terraform_data" in read("infra/terraform/modules/securedox_stack/main.tf")


def test_ansible_roles_are_idempotent_and_documented() -> None:
    required = [
        "infra/ansible/playbooks/site.yml",
        "infra/ansible/playbooks/check.yml",
        "infra/ansible/roles/linux_hardening/tasks/main.yml",
        "infra/ansible/roles/docker_host/tasks/main.yml",
        "infra/ansible/roles/monitoring_agent/tasks/main.yml",
        "infra/ansible/README.md",
    ]

    for path in required:
        assert (ROOT / path).exists()

    assert "state: present" in read("infra/ansible/roles/linux_hardening/tasks/main.yml")
    assert "restart_policy: unless-stopped" in read(
        "infra/ansible/roles/monitoring_agent/tasks/main.yml"
    )


def test_kubernetes_manifests_have_operational_controls() -> None:
    k8s = "\n".join(path.read_text() for path in (ROOT / "infra/k8s/minikube/base").glob("*.yaml"))

    for expected in [
        "kind: Deployment",
        "kind: Service",
        "kind: Ingress",
        "kind: ConfigMap",
        "kind: Secret",
        "readinessProbe",
        "livenessProbe",
        "kind: HorizontalPodAutoscaler",
        "RollingUpdate",
        "allowPrivilegeEscalation: false",
    ]:
        assert expected in k8s


def test_iac_scans_run_in_ci() -> None:
    workflow = read(".github/workflows/platform-iac.yml")

    for expected in [
        "make terraform-validate",
        "make ansible-check",
        "make iac-scan",
        "make checkov",
    ]:
        assert expected in workflow
