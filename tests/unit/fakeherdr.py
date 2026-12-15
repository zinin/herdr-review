"""In-memory stand-in for herdr_review.herdr.Herdr."""
from __future__ import annotations

from typing import Callable

from herdr_review.herdr import HerdrResult

OK = HerdrResult(True, 0, result={"type": "ok"})
SHELL_SCREEN = "user@host:~$ \n"


class FakeHerdr:
    def __init__(self):
        self.calls: list[tuple] = []
        self.log = lambda line: None
        self.mask_values: list[str] = []
        self.tab_counter = 1   # w1:t1 / w1:p1 are the caller's own tab and pane
        self.pane_counter = 1
        self.agent_status: dict[str, list[str]] = {}
        self.start_errors: dict[str, tuple[str, str]] = {}
        self.prompt_errors: dict[str, tuple[str, str]] = {}
        self.wait_ok = True
        self.wait_results: dict[str, list[bool]] = {}      # per agent, one per agent_wait; then wait_ok
        self.wait_error = ("timeout", "wait timed out")
        self.close_errors: dict[str, tuple[str, str]] = {}
        self.tab_labels: dict[str, str] = {}                # the tabs herdr has, by id; a test may relabel one
        self.pane_terminals: dict[str, str] = {}            # pane_id -> terminal_id for open panes
        self.pane_tabs: dict[str, str] = {}                 # pane_id -> tab_id for open panes
        self.tab_list_error: tuple[str, str] | None = None
        self.pane_get_errors: dict[str, tuple[str, str]] = {}
        self.on_close: dict[str, Callable[[], None]] = {}   # per tab, run while it closes: what happens meanwhile
        self.keep_screen_on_wait = False
        self.screens: dict[str, str] = {}
        self.screens_after_wait: dict[str, list[str]] = {}
        self.reads: dict[str, list[str | None]] = {}        # per agent, one per agent_read (None: it fails); then screens
        self.pane_screens: dict[str, str | None] = {}
        self.server_running = True

    def mask(self, s: str) -> str:
        for v in self.mask_values:
            s = s.replace(v, "***")
        return s

    def status_ok(self) -> bool:
        self.calls.append(("status",))
        return self.server_running

    def tab_create(self, workspace, cwd, label, env, focus=False):
        self.tab_counter += 1
        self.pane_counter += 1
        tab_id = f"w1:t{self.tab_counter}"
        pane_id = f"w1:p{self.pane_counter}"
        tid = f"term_fake_{self.pane_counter}"
        self.calls.append(("tab_create", workspace, str(cwd), label, dict(env), focus))
        self.tab_labels[tab_id] = label
        self.pane_terminals[pane_id] = tid
        self.pane_tabs[pane_id] = tab_id
        return HerdrResult(True, 0, result={
            "type": "tab_created",
            "tab": {"tab_id": tab_id, "label": label},
            "root_pane": {"pane_id": pane_id, "terminal_id": tid},
        })

    def pane_split(self, pane, direction, ratio, cwd, env):
        self.pane_counter += 1
        pane_id = f"w1:p{self.pane_counter}"
        tid = f"term_fake_{self.pane_counter}"
        self.calls.append(("pane_split", pane, direction, round(ratio, 3), str(cwd), dict(env)))
        self.pane_terminals[pane_id] = tid
        if pane in self.pane_tabs:
            self.pane_tabs[pane_id] = self.pane_tabs[pane]
        return HerdrResult(True, 0, result={"type": "pane_info", "pane": {"pane_id": pane_id, "terminal_id": tid}})

    def agent_start(self, name, kind, pane, args, timeout_ms=300000):
        self.calls.append(("agent_start", name, kind, pane, list(args)))
        if name in self.start_errors:
            code, msg = self.start_errors[name]
            self.agent_status.setdefault(name, ["blocked"])
            return HerdrResult(False, 1, error_code=code, message=msg)
        self.agent_status.setdefault(name, ["idle"])
        return HerdrResult(True, 0, result={"type": "agent_started", "agent": {"name": name, "agent_status": "idle", "pane_id": pane}})

    def agent_prompt(self, name, text, until=None, timeout_ms=None):
        self.calls.append(("agent_prompt", name, text, until, timeout_ms))
        if name in self.prompt_errors:
            code, msg = self.prompt_errors.pop(name)
            return HerdrResult(False, 1, error_code=code, message=msg)
        return HerdrResult(True, 0, result={"type": "agent_prompted", "agent": {"name": name, "agent_status": until or "done"}})

    def agent_wait(self, name, until=None, timeout_ms=None):
        self.calls.append(("agent_wait", name, until, timeout_ms))
        results = self.wait_results.get(name)
        ok = results.pop(0) if results else self.wait_ok
        queued = self.screens_after_wait.get(name)
        if queued:
            self.screens[name] = queued.pop(0)
        elif ok and not self.keep_screen_on_wait:
            self.screens[name] = "idle\n"
        if not ok:
            code, msg = self.wait_error
            return HerdrResult(False, 1, error_code=code, message=msg)
        return HerdrResult(True, 0, result={"type": "agent_info", "agent": {"name": name, "agent_status": until or "idle"}})

    def agent_get(self, name):
        self.calls.append(("agent_get", name))
        seq = self.agent_status.get(name)
        if not seq:
            return HerdrResult(False, 1, error_code="agent_not_found", message=f"agent target {name} not found")
        status = seq.pop(0) if len(seq) > 1 else seq[0]
        if status == "gone":
            self.agent_status[name] = ["gone"]
            return HerdrResult(False, 1, error_code="agent_not_found", message=f"agent target {name} not found")
        return HerdrResult(True, 0, result={"type": "agent_info", "agent": {"name": name, "agent_status": status, "launch_pending": None}})

    def agent_read(self, name, source="visible", lines=60):
        self.calls.append(("agent_read", name, source, lines))
        queued = self.reads.get(name)
        if queued:
            return queued.pop(0)
        return self.screens.get(name, f"screen of {name}\n")

    def pane_read(self, pane, source="recent-unwrapped", lines=40):
        self.calls.append(("pane_read", pane, source, lines))
        text = self.pane_screens.get(pane, SHELL_SCREEN)
        return "".join(text.splitlines(keepends=True)[-lines:]) if text is not None else None

    def agent_send_keys(self, name, *keys):
        self.calls.append(("agent_send_keys", name, tuple(keys)))
        return OK

    def tab_rename(self, tab, label):
        self.calls.append(("tab_rename", tab, label))
        if tab not in self.tab_labels:
            return HerdrResult(False, 1, error_code="tab_not_found", message=f"tab {tab} not found")
        self.tab_labels[tab] = label
        return OK

    def pane_rename(self, pane, label):
        self.calls.append(("pane_rename", pane, label))
        return OK

    def tab_get(self, tab):
        self.calls.append(("tab_get", tab))
        if tab not in self.tab_labels:
            return HerdrResult(False, 1, error_code="tab_not_found", message=f"tab {tab} not found")
        return HerdrResult(True, 0, result={"type": "tab_info", "tab": {"tab_id": tab, "label": self.tab_labels[tab], "workspace_id": "w1"}})

    def tab_list(self):
        self.calls.append(("tab_list",))
        if self.tab_list_error is not None:
            code, msg = self.tab_list_error
            return HerdrResult(False, 1, error_code=code, message=msg)
        return HerdrResult(True, 0, result={
            "type": "tab_list",
            "tabs": [{"tab_id": t, "label": lbl, "workspace_id": "w1"} for t, lbl in self.tab_labels.items()],
        })

    def pane_get(self, pane):
        self.calls.append(("pane_get", pane))
        if pane in self.pane_get_errors:
            code, msg = self.pane_get_errors[pane]
            return HerdrResult(False, 1, error_code=code, message=msg)
        if pane not in self.pane_terminals:
            return HerdrResult(False, 1, error_code="pane_not_found", message=f"pane {pane} not found")
        return HerdrResult(True, 0, result={
            "type": "pane_info",
            "pane": {"pane_id": pane, "tab_id": self.pane_tabs.get(pane), "terminal_id": self.pane_terminals[pane]},
        })

    def tab_close(self, tab):
        self.calls.append(("tab_close", tab))
        if tab in self.on_close:
            self.on_close[tab]()
        if tab in self.close_errors:
            code, msg = self.close_errors[tab]
            return HerdrResult(False, 1, error_code=code, message=msg)
        self.tab_labels.pop(tab, None)
        for p in [p for p, t in self.pane_tabs.items() if t == tab]:
            self.pane_tabs.pop(p, None)
            self.pane_terminals.pop(p, None)
        return OK

    def pane_close(self, pane):
        self.calls.append(("pane_close", pane))
        if pane in self.close_errors:
            code, msg = self.close_errors[pane]
            return HerdrResult(False, 1, error_code=code, message=msg)
        self.pane_terminals.pop(pane, None)
        self.pane_tabs.pop(pane, None)
        return OK

    def tab_focus(self, tab):
        self.calls.append(("tab_focus", tab))
        return OK

    def notification_show(self, title, body=None, sound=None):
        self.calls.append(("notification_show", title, body, sound))
        return HerdrResult(True, 0, result={"type": "notification_show", "shown": True, "reason": "shown"})

    # test helpers
    def append_pane_output(self, pane: str, text: str) -> None:
        self.pane_screens[pane] = (self.pane_screens.get(pane, SHELL_SCREEN) or "") + text

    def calls_named(self, name: str) -> list[tuple]:
        return [c for c in self.calls if c[0] == name]
