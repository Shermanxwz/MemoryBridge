#!/usr/bin/env python3
"""Provision an optional discovery scope in the operator's existing Keycloak realm.

Run on the controller after a verified native OAuth database backup. Only local
container-admin credentials are used; no credentials are printed or committed.
Existing client scopes and MemoryBridge service configuration are preserved.
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import stat
import subprocess
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

BASE = "http://127.0.0.1:18080/memorybridge-auth"
ROOT = "/admin/realms/memorybridge"
SCOPE = "devices"
CLIENT = "device-bridge-resource-server"


def container_env(name):
    doc = json.loads(subprocess.check_output(["docker", "inspect", name]))[0]
    return dict(item.split("=", 1) for item in doc["Config"]["Env"] if "=" in item)


def request(path, token=None, data=None, method=None):
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    if data is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(data).encode()
    with urlopen(Request(BASE + path, data=data, headers=headers, method=method), timeout=20) as response:
        raw = response.read(1024 * 1024)
        return json.loads(raw) if raw else None


def admin_token():
    env = container_env("memorybridge-chatgpt-auth")
    body = urlencode({"client_id": "admin-cli", "grant_type": "password",
                      "username": env["KC_BOOTSTRAP_ADMIN_USERNAME"],
                      "password": env["KC_BOOTSTRAP_ADMIN_PASSWORD"]}).encode()
    with urlopen(Request(BASE + "/realms/master/protocol/openid-connect/token", data=body),
                 timeout=20) as response:
        return json.load(response)["access_token"]


def _check_directory(descriptor, *, final=False):
    info = os.fstat(descriptor)
    owners = {os.geteuid()} if final else {0, os.geteuid()}
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid not in owners
            or stat.S_IMODE(info.st_mode) & 0o022):
        raise ValueError("unsafe configuration directory ownership or permissions")


def _check_destination(parent, name):
    try:
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) & 0o077):
        raise ValueError("unsafe existing configuration file")


def _open_private_parent(path):
    """Open a trusted destination without following any path component link."""
    path = Path(path)
    if (not path.is_absolute() or ".." in path.parts or path.name in ("", ".", "..")
            or "\x00" in str(path)):
        raise ValueError("unsafe configuration destination")
    parent = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        _check_directory(parent)
        for part in path.parts[1:-1]:
            try:
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            except FileNotFoundError:
                try:
                    os.mkdir(part, mode=0o700, dir_fd=parent)
                except FileExistsError:
                    pass
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            os.close(parent)
            parent = child
            _check_directory(parent)
        _check_directory(parent, final=True)
        _check_destination(parent, path.name)
        return parent, path.name
    except BaseException:
        os.close(parent)
        raise


def validate_output_destination(path):
    """Preflight local output before changing the shared OAuth configuration."""
    parent, _name = _open_private_parent(path)
    os.close(parent)


def private_json(path, value):
    parent, name = _open_private_parent(path)
    temporary = None
    try:
        candidate = ".config-" + secrets.token_hex(12)
        fd = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o600, dir_fd=parent)
        temporary = candidate
        with os.fdopen(fd, "w") as target:
            os.fchmod(target.fileno(), 0o600)
            json.dump(value, target, indent=2)
            target.write("\n")
            target.flush()
            os.fsync(target.fileno())
        os.replace(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)
        temporary = None
        os.fsync(parent)
    finally:
        try:
            if temporary is not None:
                os.unlink(temporary, dir_fd=parent)
        finally:
            os.close(parent)


def provision(public_url, output):
    parsed = urlsplit(public_url)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment or parsed.path != "/device-bridge/mcp"):
        raise ValueError("use the existing HTTPS host with /device-bridge/mcp")
    validate_output_destination(output)
    env = container_env("memorybridge-chatgpt")
    owners = [part.strip() for part in env["MEMORYBRIDGE_OAUTH_ALLOWED_SUBJECTS"].split(",") if part.strip()]
    if not owners:
        raise ValueError("existing owner allowlist is required")
    token = admin_token()
    defaults = request(ROOT + "/default-default-client-scopes", token)
    clients_before = request(ROOT + "/clients", token)
    scopes = request(ROOT + "/client-scopes", token)
    scope = next((item for item in scopes if item["name"] == SCOPE), None)
    if scope is not None and scope.get("description") != "Discover enrolled Device-Bridge devices":
        raise ValueError("existing devices scope is owned by another integration")
    if scope is None:
        request(ROOT + "/client-scopes", token, {
            "name": SCOPE, "description": "Discover enrolled Device-Bridge devices",
            "protocol": "openid-connect", "attributes": {
                "include.in.token.scope": "true", "display.on.consent.screen": "true",
                "consent.screen.text": "Discover enrolled Device-Bridge devices and credential references"}}, "POST")
        scope = next(item for item in request(ROOT + "/client-scopes", token) if item["name"] == SCOPE)
    scope_id = scope["id"]
    prefix = ROOT + "/client-scopes/" + scope_id + "/protocol-mappers/models"
    mappers = request(prefix, token)
    for name, audience in (("device-bridge-resource", public_url), ("device-bridge-introspection", CLIENT)):
        existing = next((item for item in mappers if item["name"] == name), None)
        if existing:
            if existing.get("config", {}).get("included.custom.audience") != audience:
                raise ValueError("existing DeviceBridge audience does not match")
            continue
        request(prefix, token, {
            "name": name, "protocol": "openid-connect", "protocolMapper": "oidc-audience-mapper",
            "consentRequired": False, "config": {"id.token.claim": "false", "access.token.claim": "true",
                "introspection.token.claim": "true", "included.custom.audience": audience}}, "POST")
    optional = request(ROOT + "/default-optional-client-scopes", token)
    if not any(item["id"] == scope_id for item in optional):
        request(ROOT + "/default-optional-client-scopes/" + scope_id, token, method="PUT")
    policies = request(ROOT + "/components?type=org.keycloak.services.clientregistration.policy.ClientRegistrationPolicy", token)
    for policy in policies:
        if policy["providerId"] == "allowed-client-templates":
            allowed = policy.setdefault("config", {}).setdefault("allowed-client-scopes", [])
            if SCOPE not in allowed:
                allowed.append(SCOPE)
                request(ROOT + "/components/" + policy["id"], token, policy, "PUT")
    resource = next((item for item in clients_before if item["clientId"] == CLIENT), None)
    if resource is None:
        request(ROOT + "/clients", token, {
            "clientId": CLIENT, "name": "Device-Bridge discovery token verifier", "protocol": "openid-connect",
            "publicClient": False, "standardFlowEnabled": False, "directAccessGrantsEnabled": False,
            "serviceAccountsEnabled": False, "fullScopeAllowed": False,
            "defaultClientScopes": [], "optionalClientScopes": []}, "POST")
        resource = next(item for item in request(ROOT + "/clients", token) if item["clientId"] == CLIENT)
    if any(resource.get(key) for key in ("publicClient", "standardFlowEnabled", "directAccessGrantsEnabled",
                                        "serviceAccountsEnabled", "fullScopeAllowed")):
        raise ValueError("existing discovery verifier has unexpected login permissions")
    secret = request(ROOT + "/clients/" + resource["id"] + "/client-secret", token)["value"]
    after = {item["id"]: item for item in request(ROOT + "/clients", token)}
    for before in clients_before:
        if before["clientId"] != CLIENT and after.get(before["id"]) != before:
            raise RuntimeError("an existing OAuth client changed during provisioning")
    if request(ROOT + "/default-default-client-scopes", token) != defaults:
        raise RuntimeError("default granted scopes changed during provisioning")
    private_json(output, {"public_url": public_url, "issuer": env["MEMORYBRIDGE_AUTH_ISSUER"],
                         "introspection_endpoint": BASE + "/realms/memorybridge/protocol/openid-connect/token/introspect",
                         "introspection_client_id": CLIENT, "introspection_client_secret": secret,
                         "allowed_subjects": owners, "catalog_path": "/var/lib/device-bridge-mcp/catalog.json",
                         "host": "127.0.0.1", "port": 18767})
    print(json.dumps({"ready": True, "scope": SCOPE, "public_url": public_url,
                      "existing_oauth_clients_unchanged": True, "default_scopes_unchanged": True,
                      "owner_count": len(owners)}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--public-url", required=True)
    parser.add_argument("--output", type=Path, default=Path("/etc/device-bridge-mcp/config.json"))
    args = parser.parse_args()
    try:
        provision(args.public_url, args.output)
    except Exception as error:
        raise SystemExit("DeviceBridge OAuth provisioning failed (" + type(error).__name__
                         + "); preserve the verified rollback backup and inspect the configuration.") from None
