# Usque HTTP/2 Fallback Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Автоматически переводить usque на `--http2 -s cloudflare.com` и запоминать режим, когда QUIC/SNI заблокированы.

**Architecture:** `UsqueProcess` получает режим транспорта и SNI и формирует команду. Daemon хранит `usque_transport` в `state.json`, применяет его к usque и переключает на `http2` при сетевых сбоях в startup, repair и hop.

**Tech Stack:** Python 3 stdlib, unittest, существующие модули `code_unlimited`.

**Spec:** `docs/superpowers/specs/2026-12-29-usque-http2-fallback-design.md`

## Global Constraints

- Python stdlib only, совместимость с Windows и Linux.
- По умолчанию команда usque остаётся прежней (QUIC, без `-s`).
- Fallback SNI: `cloudflare.com`; режим хранится в `guard/state.json`.
- Не трогать секреты и реальные конфиги при тестах.

## Review Focus

- Транспорт `http2` из старого `state.json` должен применяться сразу после рестарта daemon.
- Обычный сетевой сбой без fallback не должен ломать регистрацию при `PINNED_KEY_ERROR`.
- Fake-объекты usque в существующих тестах не имеют `set_transport` — daemon не должен падать.
- После переключения на `http2` повторные repair не должны дублировать переключение.
- `status()` должен показывать текущий транспорт.

---

### Task 1: UsqueProcess transport flags

**Files:**
- Modify: `app/code_unlimited/usque.py`
- Test: `tests/test_usque.py`

**Interfaces:**
- Produces: `usque.TRANSPORT_HTTP2 == "http2"`, `usque.HTTP2_SNI == "cloudflare.com"`,
  `UsqueProcess.__init__(..., transport="", sni="")`,
  `UsqueProcess.set_transport(transport="", sni="")`,
  `UsqueProcess.command()`.

- [ ] **Step 1: Write failing tests in `tests/test_usque.py`**

  Add `test_command_http2_uses_custom_sni`:
  create `UsqueProcess(self.paths, transport=usque.TRANSPORT_HTTP2)` and assert
  `cmd` ends with `["-b", "127.0.0.1", "-p", str(self.paths.usque_port), "--http2", "-s", "cloudflare.com"]`.
  Add `test_set_transport_updates_command`:
  create default process, call `set_transport(usque.TRANSPORT_HTTP2, "cloudflare.com")`,
  assert flags are appended; then `set_transport()` and assert original suffix only.

- [ ] **Step 2: Run tests and verify failure**

  Run: `PYTHONPATH=app python3 -m unittest tests.test_usque -v` from repo root
  (or `PYTHONPATH=app python -m unittest discover -s tests -p 'test_usque.py' -v`).
  Expected: FAIL (`AttributeError`/`TypeError` on new API).

- [ ] **Step 3: Implement in `app/code_unlimited/usque.py`**

  Add constants `TRANSPORT_HTTP2 = "http2"`, `HTTP2_SNI = "cloudflare.com"`.
  Extend `UsqueProcess.__init__` with `transport=""`, `sni=""`; add
  `set_transport(self, transport="", sni="")`.
  In `command()` append `--http2` for http2 transport and `-s <sni or HTTP2_SNI>`;
  for non-http2 append `-s <sni>` only if sni non-empty.

- [ ] **Step 4: Run tests and verify pass**

  Run: `PYTHONPATH=app python3 -m unittest tests.test_usque -v`
  Expected: all pass.

---

### Task 2: Persist usque_transport in state

**Files:**
- Modify: `app/code_unlimited/state.py`
- Test: `tests/test_core.py`

**Interfaces:**
- Produces: `state.default_state()["usque_transport"] == ""`;
  `state.load_state()` normalizes it to a string.

- [ ] **Step 1: Write failing test in `tests/test_core.py`**

  In `StateTest.test_load_defaults_and_roundtrip` (or a new `test_usque_transport_roundtrip`),
  assert default `st["usque_transport"] == ""`; write `"http2"` to state, save/load,
  assert it survives; write wrong type (`123`) and assert `load_state` returns `"123"` or
  `""` per normalization choice. Use `assertEqual(..., "")` for missing and
  `assertEqual(..., "http2")` for roundtrip.

- [ ] **Step 2: Run test to verify failure**

  Run: `PYTHONPATH=app python3 -m unittest tests.test_core.StateTest -v`
  Expected: FAIL (`KeyError`).

- [ ] **Step 3: Implement in `app/code_unlimited/state.py`**

  Add `"usque_transport": ""` to `default_state()`. In `load_state()` after `current`
  set `out["usque_transport"] = str(out.get("usque_transport") or "")`.

- [ ] **Step 4: Run tests to verify pass**

  Run: `PYTHONPATH=app python3 -m unittest tests.test_core.StateTest -v`
  Expected: all pass.

---

### Task 3: Daemon fallback

**Files:**
- Modify: `app/code_unlimited/daemon.py`
- Test: `tests/test_daemon_recovery.py`

**Interfaces:**
- Produces: `Daemon._usque_transport() -> str`, `Daemon._configure_usque_transport() -> None`,
  `Daemon._enable_http2_fallback(reason: str = "") -> bool`;
  `Daemon.status()["usque_transport"]` = `"quic"` or `"http2"`.

- [ ] **Step 1: Write failing tests in `tests/test_daemon_recovery.py`**

  Extend `FakeUsque` with `self.transport = ""`, `self.sni = ""`,
  `set_transport(self, transport="", sni="")` recording values.
  Add tests:
  - `test_repair_switches_to_http2_on_network_timeout`:
    `daemon.last_tunnel_error = daemon_mod.NETWORK_ERROR`, `probe_values=[NEW_IP]`;
    call `repair()`; assert `usque_state.transport == "http2"`, `usque_state.sni == "cloudflare.com"`,
    `state` current `NEW_IP`, `last_tunnel_error == ""`, `status()["usque_transport"] == "http2"`,
    and log contains `"HTTP/2"`.
  - `test_repair_uses_persisted_http2_after_restart`:
    create daemon with `state_file` containing `usque_transport: "http2"`;
    call `_start_usque` / ensure `usque_state.transport == "http2"` and command reflected.
  - `test_startup_wait_falls_back_to_http2_and_restores_egress`:
    fake with `startup_trace_timeout=0.05`, `probe` returns `""` first then `NEW_IP`
    after transport switch? Simplify using a probe callable returning `NEW_IP` after
    `usque_state.transport == "http2"`; append NET_LINE log; call `_startup_egress_wait()`;
    assert egress_ok true, last_tunnel_error "", state transport http2, usque set_transport.
  - `test_repair_does_not_switch_on_pinned_key_error`:
    existing test expectations plus assert transport not changed (`""`).

- [ ] **Step 2: Run tests and verify failure**

  Run: `PYTHONPATH=app python3 -m unittest tests.test_daemon_recovery -v`
  Expected: new tests FAIL.

- [ ] **Step 3: Implement in `app/code_unlimited/daemon.py`**

  Add `_usque_transport()` returning `"http2"` only when `self.state.get("usque_transport") == usque.TRANSPORT_HTTP2`.
  Add `_configure_usque_transport()`: call `set_transport` on `self.usque` if available with
  transport and `usque.HTTP2_SNI` when http2, else empty values.
  Call it in `_start_usque()` after creating/reusing usque.
  Add `_enable_http2_fallback(reason="")`: no-op False if already http2; save state under lock;
  configure usque; log `... switching usque to HTTP/2 with SNI cloudflare.com`; return True.
  In `repair()` non-pinned branch, before reconnect: if not http2 and
  (`err == NETWORK_ERROR` or `self.repair_failures >= 1`), call `_enable_http2_fallback(err)`.
  In `_hop_once()` after failed `_wait_hop_egress()` and `_drain_usque_errors()`: if
  `err == NETWORK_ERROR` and `_enable_http2_fallback(err)`, stop usque, wait port closed,
  start usque and wait port open, call `_wait_hop_egress()` again and return if value.
  In `_startup_egress_wait()`: after failed wait and drain, if err == NETWORK_ERROR and
  fallback enabled, restart usque, wait port open, wait_for_v6 again with
  `startup_trace_timeout`; on success save current/egress_ok/log and return; on failure
  continue to standard failure handling. Preserve PINNED error behavior.
  Add `"usque_transport": self._usque_transport() or "quic"` to `status()`.

- [ ] **Step 4: Run tests and fix**

  Run: `PYTHONPATH=app python3 -m unittest tests.test_daemon_recovery -v`
  Expected: all pass. Then full `PYTHONPATH=app python3 -m unittest discover -s tests -v`.

---

### Task 4: Docs and final verification

**Files:**
- Modify: `README.md`

- [ ] **Step 1:** Add a bullet under «Если что-то пошло не так»: при блокировке QUIC/SNI
  демон автоматически переключает usque на HTTP/2 (`--http2 -s cloudflare.com`) и
  запоминает это в `guard/state.json`.
- [ ] **Step 2:** Run compileall + full unittest suite for Linux; confirm all pass.
- [ ] **Step 3:** Commit changes if user asks / report diff.
