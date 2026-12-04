"""Development-only host runner for testing the collector without an image push."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
from typing import Any
from urllib.parse import urlsplit

import yaml


_NAMESPACE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


def environment_from_values(
    values_path: str | Path, kubeconfig: str | Path | None = None
) -> dict[str, str]:
    """Load the private Settings values file without printing its credentials."""
    try:
        values: Any = yaml.safe_load(Path(values_path).read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as error:
        raise ValueError("Could not read the collector values file") from error
    if not isinstance(values, dict):
        raise ValueError("Collector values must be a YAML mapping")

    api_url = values.get("apiUrl")
    cluster_id = values.get("clusterId")
    token = values.get("token")
    namespaces = values.get("namespaces")
    parsed_url = urlsplit(api_url) if isinstance(api_url, str) else None
    if (
        parsed_url is None
        or parsed_url.scheme not in {"http", "https"}
        or not parsed_url.hostname
        or not isinstance(cluster_id, str)
        or not cluster_id
        or not isinstance(token, str)
        or not token
        or not isinstance(namespaces, list)
        or not namespaces
        or any(not isinstance(item, str) or not _NAMESPACE.fullmatch(item) for item in namespaces)
    ):
        raise ValueError("Collector values need a valid API URL, cluster, token, and namespace list")

    environment = {
        "DEVOPS_AGENT_API_URL": api_url.rstrip("/"),
        "DEVOPS_AGENT_CLUSTER_ID": cluster_id,
        "DEVOPS_AGENT_COLLECTOR_TOKEN": token,
        "DEVOPS_AGENT_NAMESPACES": json.dumps(sorted(set(namespaces))),
        "DEVOPS_AGENT_LOCAL_RUNNER": "1",
    }
    if kubeconfig is not None:
        environment["DEVOPS_AGENT_KUBECONFIG"] = str(Path(kubeconfig).expanduser().resolve())
    return environment


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run the local collector source against a cluster using a downloaded values file."
    )
    parser.add_argument("--values", required=True, help="Private collector values YAML from Settings")
    parser.add_argument("--kubeconfig", help="Host kubeconfig; defaults to the standard user kubeconfig")
    args = parser.parse_args()
    if args.kubeconfig and not Path(args.kubeconfig).expanduser().is_file():
        parser.error("The specified kubeconfig file does not exist")

    for name, value in environment_from_values(args.values, args.kubeconfig).items():
        os.environ[name] = value

    from agent_collector.main import main as collector_main

    collector_main()


if __name__ == "__main__":
    main()
