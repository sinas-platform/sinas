"""Code execution service for agent sandbox code execution.

Allows agents with 'codeExecution' in their system_tools list to generate
and run Python code in pooled sandbox containers (untrusted execution).
"""
import asyncio
import json
import logging
import time
import uuid
from typing import Any, Optional

from app.core.config import settings
from app.services.executor.base import OfflineSandboxUnavailable

logger = logging.getLogger(__name__)

# Tool definition exposed to LLMs
_BASE_DESCRIPTION = (
    "Execute Python code in a sandboxed environment. Use this to run calculations, "
    "process data, test algorithms, or perform any computational task. The code runs "
    "in an isolated container with internet access. "
    "To access user-uploaded files, fetch them by URL using urllib.request or requests. "
    "The last expression in your code will be captured as the result."
)

# For agents whose codeExecution has `internet: false`: the sandbox has no
# network at all, so the model must not be told to fetch files by URL.
_OFFLINE_DESCRIPTION = (
    "Execute Python code in a sandboxed environment. Use this to run calculations, "
    "process data, test algorithms, or perform any computational task. The code runs "
    "in an isolated container WITHOUT network access: there is no internet and no DNS, "
    "so URLs (including links to uploaded files) cannot be fetched and nothing can be "
    "downloaded or installed. Work with the data you put in the code itself. "
    "The last expression in your code will be captured as the result."
)

_CODE_EXECUTION_TOOL_TEMPLATE = {
    "type": "function",
    "function": {
        "name": "execute_code",
        "description": _BASE_DESCRIPTION,
        "parameters": {
            "type": "object",
            "properties": {
                "code": {
                    "type": "string",
                    "description": "Python code to execute. The last expression's value is captured as the result.",
                },
                "description": {
                    "type": "string",
                    "description": "Brief description of what this code does (for logging/display).",
                },
            },
            "required": ["code"],
        },
    },
}


def _offline_skips_packages() -> bool:
    """Offline k8s pods skip the in-pod dependency install (pip needs the
    network), so the approved packages aren't there unless baked in."""
    return settings.sandbox_executor == "k8s_pod" and settings.k8s_sandbox_install_dependencies


async def get_tool_definition(db, internet: bool = True) -> dict[str, Any]:
    """Return the OpenAI-format tool definition for code execution.

    Dynamically injects the list of approved packages so the LLM knows
    exactly what is available. internet=False describes the network-less
    sandbox an agent with `{"name": "codeExecution", "internet": false}`
    runs in.
    """
    from sqlalchemy import select
    from app.models.dependency import Dependency

    import copy
    tool = copy.deepcopy(_CODE_EXECUTION_TOOL_TEMPLATE)

    try:
        result = await db.execute(select(Dependency.package_name))
        package_names = [row[0] for row in result.all()]
    except Exception:
        package_names = []

    base = _BASE_DESCRIPTION if internet else _OFFLINE_DESCRIPTION
    if package_names and not (not internet and _offline_skips_packages()):
        pkg_list = ", ".join(sorted(package_names))
        tool["function"]["description"] = base + f" Installed packages: {pkg_list}."
    else:
        tool["function"]["description"] = (
            base + " Only the Python standard library is available."
        )

    return tool


async def _agent_allows_internet(chat_id: Optional[str]) -> bool:
    """Whether the chat's agent lets its codeExecution reach the internet.

    Raises when the chat's agent can't be read: the caller refuses the run
    rather than guess (an offline agent must never run online by accident).
    """
    if not chat_id or chat_id == "None":
        return True  # no chat, no agent: nothing asks for an offline sandbox
    from sqlalchemy import select as _select

    from app.core.database import AsyncSessionLocal as _SessionLocal
    from app.models.agent import Agent as _Agent
    from app.models.chat import Chat as _Chat
    from app.services.system_tool_helpers import code_execution_internet

    async with _SessionLocal() as _db:
        system_tools = (
            await _db.execute(
                _select(_Agent.system_tools)
                .join(_Chat, _Chat.agent_id == _Agent.id)
                .where(_Chat.id == chat_id)
            )
        ).scalar_one_or_none()
    return code_execution_internet(system_tools or [])


async def execute(
    code: str,
    timeout: Optional[int] = None,
    user_id: Optional[str] = None,
    chat_id: Optional[str] = None,
    internet: Optional[bool] = None,
) -> dict[str, Any]:
    """
    Execute Python code in a sandbox container (untrusted execution).

    Routes to the configured sandbox executor:
    - docker_pool: a reusable container from the warm pool.
    - docker_ephemeral: a fresh single-use container from the baked image.
    - k8s_pod: a fresh single-use Kubernetes pod.

    internet=False runs the code without any network access; None (the
    default) takes it from the chat's agent (`{"name": "codeExecution",
    "internet": false}`). Offline runs never use the warm pool (its
    containers sit on the sandbox network): on docker_pool and
    docker_ephemeral they get a network-less single-use container, on
    k8s_pod a pod the chart's deny-all-egress policy selects. A backend
    that can't guarantee no network refuses the run instead.

    Returns:
        {"stdout": str, "stderr": str, "result": any, "duration_ms": int}
    """
    effective_timeout = timeout or settings.code_execution_timeout
    execution_id = str(uuid.uuid4())

    # Metering leaf: one op per codeExecution tool call
    from app.services import metering

    await metering.record(metering.OperationKind.CODE)

    if not settings.code_execution_enabled:
        # Belt and braces: the tool isn't advertised when disabled, but a model
        # can still emit a call for a tool it saw earlier in the conversation.
        return {
            "stdout": "",
            "stderr": "Code execution is disabled on this deployment.",
            "result": None,
            "duration_ms": 0,
            "error": "Code execution is disabled on this deployment.",
        }
    start_time = time.time()

    if internet is None:
        try:
            internet = await _agent_allows_internet(chat_id)
        except Exception as e:
            logger.error(f"Could not read the agent's codeExecution settings for chat {chat_id}: {e}")
            msg = (
                "Could not read this agent's codeExecution settings, so the code was not run "
                "(it may have to run without internet access)."
            )
            return {"stdout": "", "stderr": msg, "result": None, "duration_ms": 0, "error": msg}

    # Workbench sync (copy-in): when the chat's agent opted into the
    # workbench, materialize its tree into this execution and persist
    # changes back afterwards (see _finalize_workbench below).
    workbench_input: dict[str, Any] = {}
    workbench_skipped_in: list[dict[str, Any]] = []
    workbench_base_hashes: Optional[dict[str, Optional[str]]] = None
    workbench_lazy: list[dict[str, Any]] = []
    workbench_chat_id: Optional[str] = None
    if chat_id:
        from sqlalchemy import select as _select

        from app.core.database import AsyncSessionLocal as _SessionLocal
        from app.models.chat import Chat as _Chat
        from app.services import workbench as workbench_service

        try:
            async with _SessionLocal() as _db:
                _chat = (
                    await _db.execute(_select(_Chat).where(_Chat.id == chat_id))
                ).scalar_one_or_none()
                if _chat and await workbench_service.chat_has_workbench_enabled(_db, _chat):
                    manifest = await workbench_service.build_sync_manifest(_db, _chat)
                    await _db.commit()  # get_or_create may have inserted the workbench row
                    workbench_chat_id = str(_chat.id)
                    workbench_skipped_in = manifest["skipped"]
                    workbench_lazy = manifest["lazy"]
                    # The tree the run starts from: copy-out refuses to
                    # overwrite a file that changed meanwhile (see
                    # apply_sync_changes).
                    workbench_base_hashes = {
                        e["path"]: e["sha256"] for e in manifest["files"] + manifest["lazy"]
                    }
                    workbench_input = {
                        "workbench_files": manifest["files"],
                        "workbench_lazy": [
                            {"path": e["path"]} for e in manifest["lazy"]
                        ],
                        "workbench_limits": {
                            "max_file_bytes": settings.workbench_sync_max_file_bytes,
                            "max_total_bytes": settings.workbench_sync_max_total_bytes,
                        },
                    }
        except Exception as e:
            logger.error(f"Workbench copy-in failed for chat {chat_id}: {e}")

    async def _fetch_workbench_file(path: str) -> dict[str, Any]:
        """Serve a lazy-fetch request from the sandbox (pause-channel handler)."""
        if workbench_chat_id is None:
            return {"path": path, "error": "no workbench bound to this execution"}
        try:
            async with _SessionLocal() as _db:
                _chat = (
                    await _db.execute(_select(_Chat).where(_Chat.id == workbench_chat_id))
                ).scalar_one_or_none()
                if not _chat:
                    return {"path": path, "error": "chat not found"}
                return await workbench_service.fetch_file_bytes(
                    _db, _chat, path, settings.workbench_lazy_fetch_max_bytes
                )
        except Exception as e:
            logger.error(f"Workbench lazy fetch failed for chat {workbench_chat_id}: {e}")
            return {"path": path, "error": f"fetch failed: {e}"}

    fetch_handler = _fetch_workbench_file if chat_id else None

    async def _finalize_workbench(res: dict[str, Any]) -> dict[str, Any]:
        """Copy-out: persist created/changed files, strip the blob payload."""
        if workbench_chat_id is None:
            return res
        changes = res.pop("workbench_changes", None)
        return_skipped = res.pop("workbench_return_skipped", None)
        info: dict[str, Any] = {}
        if changes:
            try:
                async with _SessionLocal() as _db:
                    _chat = (
                        await _db.execute(_select(_Chat).where(_Chat.id == workbench_chat_id))
                    ).scalar_one_or_none()
                    if _chat:
                        sync = await workbench_service.apply_sync_changes(
                            _db, _chat, str(_chat.user_id), changes,
                            base_hashes=workbench_base_hashes,
                        )
                        await _db.commit()
                        info["synced"] = sync["synced"]
                        if sync["rejected"]:
                            info["rejected"] = sync["rejected"]
                        if sync.get("conflicts"):
                            info["conflicts"] = sync["conflicts"]
            except Exception as e:
                logger.error(f"Workbench copy-out failed for chat {workbench_chat_id}: {e}")
                info["error"] = f"Failed to persist workbench changes: {e}"
        if workbench_skipped_in:
            info["not_materialized"] = workbench_skipped_in
        if workbench_lazy:
            info["lazy"] = [
                {"path": e["path"], "size_bytes": e["size_bytes"]} for e in workbench_lazy
            ]
        if return_skipped:
            info["not_synced_back"] = return_skipped
        if info:
            res["workbench"] = info
        return res

    # Wrap the user code so we capture stdout and the last expression result.
    wrapper_code = _build_wrapper(code, workbench=workbench_chat_id is not None)

    payload = {
        "action": "execute_inline",
        "function_code": wrapper_code,
        "execution_id": execution_id,
        "function_namespace": "_code_execution",
        "function_name": "handler",
        "timeout": effective_timeout,
        "input_data": workbench_input,
        "context": {
            "user_id": user_id or "",
            "user_email": "",
            "access_token": "",
            "execution_id": execution_id,
            "trigger_type": "code_execution",
            "chat_id": chat_id or "",
        },
    }

    def _error(exc: Exception) -> dict[str, Any]:
        logger.error(f"Code execution error: {exc}")
        return {
            "stdout": "",
            "stderr": str(exc),
            "result": None,
            "duration_ms": int((time.time() - start_time) * 1000),
            "error": str(exc),
        }

    if settings.sandbox_executor == "disabled":
        return _error(
            RuntimeError(
                "Code execution is disabled on this deployment (SANDBOX_EXECUTOR=disabled)."
            )
        )

    # k8s: a fresh single-use pod per execution (no pool).
    if settings.sandbox_executor == "k8s_pod":
        from app.core.database import AsyncSessionLocal
        from app.services.executor._k8s_runtime import (
            create_sandbox_pod,
            delete_sandbox_pod,
            run_payload_in_pod,
        )

        try:
            async with AsyncSessionLocal() as db:
                name, namespace = await create_sandbox_pod(
                    db, execution_id=execution_id, internet=internet
                )
            try:
                wire = await run_payload_in_pod(
                    name, namespace, payload, effective_timeout, fetch_handler=fetch_handler
                )
                return await _finalize_workbench(
                    _shape_code_result(wire, int((time.time() - start_time) * 1000))
                )
            finally:
                await delete_sandbox_pod(name, namespace)
        except Exception as e:
            return _error(e)

    # Ephemeral: a fresh single-use container from the baked image (no pool).
    # Offline runs on a pool deployment take this path too: pool containers
    # are reused on the sandbox network, a network-less one is made per run.
    if settings.sandbox_executor == "docker_ephemeral" or (
        not internet and settings.sandbox_executor == "docker_pool"
    ):
        from app.core.database import AsyncSessionLocal
        from app.services.executor._ephemeral_runtime import (
            create_ephemeral_container,
            remove_ephemeral_container,
        )

        try:
            async with AsyncSessionLocal() as db:
                _client, container, name = await create_ephemeral_container(
                    db, execution_id=execution_id, internet=internet
                )
            try:
                return await _finalize_workbench(
                    await _run_code_payload(
                        container, payload, execution_id, effective_timeout, start_time,
                        fetch_handler=fetch_handler,
                    )
                )
            finally:
                await remove_ephemeral_container(container, name)
        except Exception as e:
            return _error(e)

    if not internet:
        # Fail closed: no other backend can promise a network-less sandbox.
        return _error(
            OfflineSandboxUnavailable(
                "This agent's code must run without internet access, which the "
                f"{settings.sandbox_executor!r} sandbox can't guarantee. The code was not run."
            )
        )

    # Default: a reusable container from the warm pool.
    from app.services.container_pool import container_pool

    pc = await container_pool.acquire(chat_id=chat_id)
    logger.info(f"Acquired sandbox container {pc.name} for code execution (chat={chat_id})")

    # The wrapper purges every other chat's blob cache before user code runs,
    # so the backend's view of "blobs this container holds" is per chat too:
    # keep only this chat's set, forget the rest.
    chat_key = chat_id or ""
    known_for_chat = pc.known_hashes.get(chat_key, set())
    pc.known_hashes = {chat_key: known_for_chat}

    # Delta copy-in: blobs this container has already seen ride as cached
    # references instead of bytes (a wiped cache degrades to lazy fetch in
    # the wrapper, so this is purely an optimization).
    shipped_hashes: set[str] = set()
    eager_files = workbench_input.get("workbench_files") or []
    if eager_files:
        delta_files = []
        for entry in eager_files:
            sha = entry.get("sha256")
            if sha:
                shipped_hashes.add(sha)
            if sha and sha in known_for_chat:
                delta_files.append({"path": entry["path"], "sha256": sha, "cached": True})
            else:
                delta_files.append(entry)
        payload["input_data"] = {**workbench_input, "workbench_files": delta_files}

    pool_fetch_handler = fetch_handler
    if fetch_handler is not None:

        async def pool_fetch_handler(path: str) -> dict[str, Any]:
            resp = await fetch_handler(path)
            # The wrapper caches fetched blobs too — remember them so the
            # next execution on this container ships a reference.
            if resp.get("sha256"):
                known_for_chat.add(resp["sha256"])
            return resp

    tainted = False
    try:
        container = await asyncio.to_thread(container_pool.client.containers.get, pc.name)
        result = await _run_code_payload(
            container, payload, execution_id, effective_timeout, start_time,
            fetch_handler=pool_fetch_handler,
        )
        if result.get("error") is None:
            known_for_chat.update(shipped_hashes)
        # Discard the container if the run errored (avoid handing leaked state on).
        if result.get("error") is not None:
            tainted = True
        return await _finalize_workbench(result)
    except Exception as e:
        tainted = True
        return _error(e)
    finally:
        await asyncio.to_thread(container_pool.release, pc.name, tainted=tainted)


def _write_file_into_container(container, path: str, data: bytes) -> None:
    """Write bytes to a path inside the container via a stdin pipe (atomic:
    written to a temp path, then renamed)."""
    import socket as _sock_mod

    api = container.client.api
    exec_id = api.exec_create(
        container.id,
        [
            "python3", "-c",
            f'import sys, os; open("{path}.tmp","wb").write(sys.stdin.buffer.read()); '
            f'os.replace("{path}.tmp", "{path}")',
        ],
        stdin=True,
        stdout=True,
        stderr=True,
    )["Id"]
    sock = api.exec_start(exec_id, socket=True)
    sock._sock.sendall(data)
    sock._sock.shutdown(_sock_mod.SHUT_WR)
    sock.read()
    sock.close()


async def _run_code_payload(
    container,
    payload: dict[str, Any],
    execution_id: str,
    effective_timeout: int,
    start_time: float,
    fetch_handler=None,
) -> dict[str, Any]:
    """Run a code-execution payload in `container` and parse the result.

    Shared by the pooled and ephemeral code-execution paths; only the
    container lifecycle around this call differs. While the execution runs,
    the wrapper may request workbench files over the pause channel; each
    request is served through `fetch_handler` and the wait re-entered.
    Raises on Docker/infra errors (callers convert those to an error result).
    """
    from app.services.executor._wire import (
        build_wait_script,
        fetch_response_path,
        parse_wait_output,
    )

    eid = execution_id
    request_path = f"/tmp/exec_request_{eid}.json"

    await asyncio.to_thread(
        _write_file_into_container, container, request_path, json.dumps(payload).encode("utf-8")
    )

    deadline = time.time() + effective_timeout
    first_wait = True
    fetches_served = 0
    while True:
        remaining = max(1.0, deadline - time.time())
        exec_result = await asyncio.to_thread(
            container.exec_run,
            cmd=["python3", "-c", build_wait_script(eid, remaining, write_trigger=first_wait)],
            stdout=True,
            stderr=True,
        )
        first_wait = False
        duration_ms = int((time.time() - start_time) * 1000)
        raw_output = (
            exec_result.output.decode("utf-8", errors="replace") if exec_result.output else ""
        )
        envelope = parse_wait_output(raw_output)

        if envelope is None:
            if exec_result.exit_code != 0:
                return {
                    "stdout": "",
                    "stderr": raw_output,
                    "result": None,
                    "duration_ms": duration_ms,
                    "error": "Code execution failed",
                }
            return {
                "stdout": raw_output,
                "stderr": "",
                "result": None,
                "duration_ms": duration_ms,
            }

        if envelope["kind"] == "fetch":
            req = envelope.get("req") or {}
            path = req.get("path", "")
            fetches_served += 1
            if fetch_handler is None:
                resp: dict[str, Any] = {"path": path, "error": "lazy fetch is not available"}
            elif fetches_served > settings.workbench_lazy_fetch_max_calls:
                resp = {"path": path, "error": "lazy fetch call limit reached for this execution"}
            else:
                resp = await fetch_handler(path)
            await asyncio.to_thread(
                _write_file_into_container,
                container,
                fetch_response_path(eid),
                json.dumps(resp).encode("utf-8"),
            )
            continue

        return _shape_code_result(envelope["data"], duration_ms)


# Keys the wrapper adds next to its stdout/result for the copy-out step.
_WRAPPER_EXTRAS = ("workbench_changes", "workbench_return_skipped")


def _shape_code_result(
    result_data: dict[str, Any], duration_ms: int
) -> dict[str, Any]:
    """Map a wire result dict to the code-execution tool's result shape.

    The executor reports the wrapper's return value under "result"
    ({"status": "completed", "result": <wrapper output>}); the run's own
    stdout, status and error live in that inner dict. Lift it out, or a run
    whose code raised reads as completed, with an empty stdout.
    """
    inner = result_data.get("result")
    if (
        result_data.get("status") == "completed"
        and isinstance(inner, dict)
        and inner.get("status") in ("completed", "failed")
        and "stdout" in inner
    ):
        extras = {k: inner[k] for k in _WRAPPER_EXTRAS if k in inner}
        return {**_shape_wire_result(inner, duration_ms), **extras}
    return _shape_wire_result(result_data, duration_ms)


def _shape_wire_result(
    result_data: dict[str, Any], duration_ms: int
) -> dict[str, Any]:
    if result_data.get("status") == "failed":
        return {
            "stdout": result_data.get("stdout", ""),
            "stderr": result_data.get("stderr", result_data.get("error", "")),
            "result": None,
            "duration_ms": duration_ms,
            "error": result_data.get("error", "Execution failed"),
        }

    return {
        "stdout": result_data.get("stdout", ""),
        "stderr": result_data.get("stderr", ""),
        "result": result_data.get("result"),
        "duration_ms": duration_ms,
    }


def _build_wrapper(user_code: str, workbench: bool = False) -> str:
    """Wrap user code to capture stdout and the last expression result.

    With workbench=True the wrapper materializes the chat's workbench files
    (passed via input_data) into a fresh temp directory, chdirs into it for
    the user code, and afterwards reports created/changed files back (by
    sha256 diff) as output["workbench_changes"] for the backend to persist.
    The temp tree is always removed — pooled containers must not leak one
    chat's files into the next execution.
    """
    # The wrapper captures stdout and evaluates the code, trying to capture
    # the last expression as a result value.
    user_code_repr = repr(user_code)
    workbench_setup = ""
    workbench_teardown = ""
    if workbench:
        workbench_setup = '''
    import builtins as _builtins
    import io as _io
    import os as _os, base64 as _b64, hashlib as _hashlib, shutil as _shutil, tempfile as _tempfile, time as _time
    _wb_files = (input_data or {}).get("workbench_files") or []
    _wb_lazy = (input_data or {}).get("workbench_lazy") or []
    _wb_limits = (input_data or {}).get("workbench_limits") or {}
    _wb_eid = (context or {}).get("execution_id", "")
    _wb_hashes = {}
    _wb_lazy_unfetched = set()
    # Resolved: paths are matched against it via relpath(abspath(...)), and
    # abspath follows the cwd, which the OS reports symlink-free (macOS /tmp).
    _wb_root = _os.path.realpath(_tempfile.mkdtemp(prefix="workbench_"))
    _wb_old_cwd = _os.getcwd()
    # Blob cache is namespaced per chat, and every OTHER chat's cache is
    # purged here — before any user code runs — so a pooled container that
    # served chat A can never expose A's files to chat B's untrusted code.
    _wb_chat = "".join(
        _c for _c in str((context or {}).get("chat_id") or "") if _c.isalnum() or _c in "-_"
    ) or "_none"
    _wb_cache_root = "/tmp/wb_cache"
    _wb_cache_dir = _os.path.join(_wb_cache_root, _wb_chat)
    try:
        for _other in _os.listdir(_wb_cache_root):
            if _other != _wb_chat:
                _shutil.rmtree(_os.path.join(_wb_cache_root, _other), ignore_errors=True)
    except OSError:
        pass

    def _wb_cache_put(sha, data):
        try:
            _os.makedirs(_wb_cache_dir, exist_ok=True)
            _cp = _os.path.join(_wb_cache_dir, sha)
            if not _os.path.exists(_cp):
                with _wb_real_open(_cp + ".tmp", "wb") as _fh:
                    _fh.write(data)
                _os.replace(_cp + ".tmp", _cp)
            # Bounded cache: drop oldest blobs beyond 256 entries.
            _entries = sorted(
                (_os.path.join(_wb_cache_dir, _n) for _n in _os.listdir(_wb_cache_dir)),
                key=lambda _e: _os.path.getmtime(_e),
            )
            for _old in _entries[:-256]:
                try:
                    _os.remove(_old)
                except OSError:
                    pass
        except OSError:
            pass  # cache is an optimization; never fail the run over it

    _wb_real_open = _builtins.open
    for _f in _wb_files:
        _p = _os.path.join(_wb_root, _f["path"])
        _os.makedirs(_os.path.dirname(_p), exist_ok=True)
        if _f.get("cached"):
            # Delta copy-in: the backend believes this container already
            # holds the blob. A cache miss (restarted/wiped container)
            # degrades to a lazy stub — fetched on first read.
            _cp = _os.path.join(_wb_cache_dir, _f["sha256"])
            if _os.path.exists(_cp):
                _shutil.copyfile(_cp, _p)
                _wb_hashes[_f["path"]] = _f["sha256"]
            else:
                with _wb_real_open(_p, "wb"):
                    pass
                _wb_lazy_unfetched.add(_f["path"])
        else:
            _data = _b64.b64decode(_f["content_b64"])
            with _wb_real_open(_p, "wb") as _fh:
                _fh.write(_data)
            _wb_hashes[_f["path"]] = _f["sha256"]
            _wb_cache_put(_f["sha256"], _data)
    for _f in _wb_lazy:
        _p = _os.path.join(_wb_root, _f["path"])
        _os.makedirs(_os.path.dirname(_p), exist_ok=True)
        with _wb_real_open(_p, "wb"):
            pass  # stub — real bytes arrive on first read via workbench_fetch
        _wb_lazy_unfetched.add(_f["path"])
    _os.chdir(_wb_root)

    def workbench_fetch(path, _timeout=120):
        """Fetch a lazy workbench file's real bytes from the backend.

        Reads of lazy files through open() call this automatically; call it
        explicitly before handing a lazy path to native code (numpy.memmap,
        database engines) that bypasses Python's open().
        """
        _rel = _os.path.relpath(_os.path.abspath(path), _wb_root).replace(_os.sep, "/")
        if _rel not in _wb_lazy_unfetched:
            return path
        _req = "/tmp/wb_fetch_req_" + _wb_eid + ".json"
        _resp = "/tmp/wb_fetch_resp_" + _wb_eid + ".json"
        with open(_req + ".tmp", "w") as _fh:
            json.dump({"path": _rel}, _fh)
        _os.replace(_req + ".tmp", _req)
        _deadline = _time.time() + _timeout
        while _time.time() < _deadline:
            if _os.path.exists(_resp):
                try:
                    with open(_resp) as _fh:
                        _data = json.load(_fh)
                except (ValueError, OSError):
                    _time.sleep(0.05)
                    continue
                _os.remove(_resp)
                if _data.get("error"):
                    raise IOError("workbench fetch of '" + _rel + "' failed: " + str(_data["error"]))
                _bytes = _b64.b64decode(_data.get("content_b64", ""))
                _full = _os.path.join(_wb_root, _rel)
                with open(_full + ".tmp", "wb") as _fh:
                    _fh.write(_bytes)
                _os.replace(_full + ".tmp", _full)
                _wb_lazy_unfetched.discard(_rel)
                _wb_sha = _data.get("sha256") or _hashlib.sha256(_bytes).hexdigest()
                _wb_hashes[_rel] = _wb_sha
                _wb_cache_put(_wb_sha, _bytes)
                return path
            _time.sleep(0.1)
        raise TimeoutError("workbench fetch of '" + _rel + "' timed out")

    def _wb_open(file, *args, **kwargs):
        _rel = None
        if isinstance(file, (str, bytes, _os.PathLike)) and _wb_lazy_unfetched:
            try:
                _fp = _os.fsdecode(file)
                _rel = _os.path.relpath(_os.path.abspath(_fp), _wb_root).replace(_os.sep, "/")
            except (OSError, ValueError, TypeError):
                _rel = None
        if _rel is not None and _rel in _wb_lazy_unfetched:
            _mode = args[0] if args else kwargs.get("mode", "r")
            _m = str(_mode)
            if "w" in _m or "x" in _m:
                # A replacing mode never needs the old bytes, so no fetch —
                # which also lets a file above the fetch limit be replaced.
                # Exclusive creation fails while the stub is there (as on
                # any file system) and succeeds once the code removed it.
                # Either way the path stops being lazy only when the open
                # succeeded: a failed open leaves an empty stub (or nothing)
                # that copy-out must keep ignoring, or it would save empty
                # bytes over the real file.
                _fh = _wb_real_open(file, *args, **kwargs)
                _wb_lazy_unfetched.discard(_rel)
                return _fh
            # Reading or appending needs the real bytes first — and a failed
            # fetch must raise, never fall through to the stub.
            workbench_fetch(_fp)
        return _wb_real_open(file, *args, **kwargs)

    _builtins.open = _wb_open
    _io.open = _wb_open
    _user_ns["workbench_fetch"] = workbench_fetch
'''
        workbench_teardown = '''
    _builtins.open = _wb_real_open
    _io.open = _wb_real_open
    _wb_changes = []
    _wb_return_skipped = []
    try:
        _max_file = int(_wb_limits.get("max_file_bytes") or 2 * 1024 * 1024)
        _max_total = int(_wb_limits.get("max_total_bytes") or 32 * 1024 * 1024)
        _total = 0
        for _dirpath, _dirnames, _filenames in _os.walk(_wb_root):
            # Hidden directories are tool caches (.venv, .cache, ...), never
            # workbench content: workbench paths reject hidden directory
            # segments (_validate_path), so nothing under one can be a file
            # the chat owns. Hidden files at any level are kept.
            _dirnames[:] = [_d for _d in _dirnames if not _d.startswith(".")]
            for _fn in _filenames:
                _full = _os.path.join(_dirpath, _fn)
                _rel = _os.path.relpath(_full, _wb_root).replace(_os.sep, "/")
                if _os.path.islink(_full):
                    continue
                if _rel in _wb_lazy_unfetched:
                    # Still a stub — the empty bytes are not the file's state.
                    continue
                _size = _os.path.getsize(_full)
                if _size > _max_file or _total + _size > _max_total:
                    _wb_return_skipped.append({"path": _rel, "size_bytes": _size})
                    continue
                with open(_full, "rb") as _fh:
                    _data = _fh.read()
                _digest = _hashlib.sha256(_data).hexdigest()
                if _wb_hashes.get(_rel) == _digest:
                    continue
                _total += _size
                _wb_changes.append({"path": _rel, "content_b64": _b64.b64encode(_data).decode()})
    except Exception as _wb_exc:
        _wb_return_skipped.append({"path": "<walk>", "error": str(_wb_exc)})
    finally:
        try:
            _os.chdir(_wb_old_cwd)
        except Exception:
            _os.chdir("/tmp")
        _shutil.rmtree(_wb_root, ignore_errors=True)
    output["workbench_changes"] = _wb_changes
    if _wb_return_skipped:
        output["workbench_return_skipped"] = _wb_return_skipped
'''
    return f'''
import sys, io, json, traceback

def handler(input_data, context):
    """Wrapper that executes user code and captures output."""
    old_stdout = sys.stdout
    old_stderr = sys.stderr
    captured_stdout = io.StringIO()
    captured_stderr = io.StringIO()
    sys.stdout = captured_stdout
    sys.stderr = captured_stderr

    result = None
    error = None
    # User code runs in its own module-like namespace. Running it in the
    # handler's frame instead (bare exec/eval) relies on locals() being one
    # shared dict across calls, which stopped being true in Python 3.13
    # (PEP 667): the exec'd statements' names vanish before the trailing
    # expression is evaluated, and every program ending in an expression
    # fails with a NameError.
    _user_ns = {{"__name__": "__main__", "__builtins__": __builtins__}}
{workbench_setup}
    try:
        user_code = {user_code_repr}
        # Try to split into statements and eval the last one for a result
        import ast
        try:
            tree = ast.parse(user_code)
            if tree.body and isinstance(tree.body[-1], ast.Expr):
                # Last statement is an expression — eval it separately
                last_expr = ast.Expression(tree.body[-1].value)
                module = ast.Module(body=tree.body[:-1], type_ignores=[])
                exec(compile(module, "<code>", "exec"), _user_ns)
                result = eval(compile(last_expr, "<code>", "eval"), _user_ns)
            else:
                exec(compile(tree, "<code>", "exec"), _user_ns)
        except SyntaxError:
            exec(user_code, _user_ns)
    except Exception as e:
        error = traceback.format_exc()

    sys.stdout = old_stdout
    sys.stderr = old_stderr

    output = {{
        "stdout": captured_stdout.getvalue(),
        "stderr": captured_stderr.getvalue(),
    }}
{workbench_teardown}
    if error:
        output["error"] = error
        output["status"] = "failed"
    else:
        output["status"] = "completed"
        # Try to serialize result
        try:
            json.dumps(result)
            output["result"] = result
        except (TypeError, ValueError):
            output["result"] = repr(result) if result is not None else None

    return output
'''
