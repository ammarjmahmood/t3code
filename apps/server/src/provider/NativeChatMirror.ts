// @effect-diagnostics nodeBuiltinImport:off -- spawns detached native-chat mirror process outside Effect services.
import * as NodeChildProcess from "node:child_process";
import * as NodeFS from "node:fs";
import * as NodeOS from "node:os";
import * as NodePath from "node:path";
import * as Effect from "effect/Effect";

const MIRROR_CANDIDATES = () => [
  NodePath.join(NodeOS.homedir(), ".local", "share", "t3-native-mirror", "mirror.py"),
  NodePath.join(process.cwd(), "extras", "native-chat-mirror", "mirror.py"),
];

let lastMirrorTriggerAt = 0;
const MIN_TRIGGER_INTERVAL_MS = 3_000;

/**
 * Triggers a best-effort, non-blocking sync of T3 Code's Antigravity and Cursor/Grok
 * sessions into the native desktop apps (~/.gemini/antigravity and ~/.grok/agent-host-daemon).
 * Disable with `T3CODE_NATIVE_CHAT_MIRROR=0`.
 */
export function triggerNativeChatMirror(driver: string): Effect.Effect<void> {
  return Effect.sync(() => {
    const enabled = process.env.T3CODE_NATIVE_CHAT_MIRROR?.trim().toLowerCase();
    if (enabled === "0" || enabled === "false" || enabled === "off") return;
    if (driver !== "antigravity" && driver !== "cursor") return;

    const now = Date.now();
    if (now - lastMirrorTriggerAt < MIN_TRIGGER_INTERVAL_MS) return;

    const scriptPath = MIRROR_CANDIDATES().find((candidate) => NodeFS.existsSync(candidate));
    if (!scriptPath) return;

    lastMirrorTriggerAt = now;
    try {
      const child = NodeChildProcess.spawn("python3", [scriptPath], {
        detached: true,
        stdio: "ignore",
      });
      child.unref();
    } catch {
      // Best-effort mirroring must never disrupt a T3 run.
    }
  });
}
