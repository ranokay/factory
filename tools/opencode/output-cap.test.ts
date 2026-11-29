import assert from "node:assert/strict"
import { chmodSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { test } from "bun:test"
import { FactoryOutputCapPlugin } from "./output-cap.ts"

type Reply = { output: string; warning?: string }

// A stub `run` records what the plugin sent and replies with a canned JSON object.
function withRunner(reply: Reply | "fail", run: (home: string) => Promise<void>): Promise<void> {
  const home = mkdtempSync(join(tmpdir(), "factory-output-cap-"))
  const previousHome = process.env.HOME
  process.env.HOME = home
  const toolsDir = join(home, ".agents", "tools")
  mkdirSync(toolsDir, { recursive: true })
  const capture = join(home, "capture.json")
  const body =
    reply === "fail"
      ? "exit 3"
      : `cat > "${capture}"\nprintf '%s' '${JSON.stringify(reply).replace(/'/g, "'\\''")}'`
  writeFileSync(join(toolsDir, "run"), `#!/bin/sh\nprintf '%s ' "$@" > "${join(home, "argv")}"\n${body}\n`)
  chmodSync(join(toolsDir, "run"), 0o755)
  return run(home).finally(() => {
    process.env.HOME = previousHome
    rmSync(home, { recursive: true, force: true })
  })
}

async function hookFor(): Promise<(input: unknown, output: { title: string; output: string; metadata: unknown }) => Promise<void>> {
  const plugin = (await FactoryOutputCapPlugin()) as unknown as {
    "tool.execute.after": (input: unknown, output: { title: string; output: string; metadata: unknown }) => Promise<void>
  }
  return plugin["tool.execute.after"]
}

test("the plugin runs the shared output_cap entry point and replaces output.output", async () => {
  await withRunner({ output: "CAPPED" }, async (home) => {
    const hook = await hookFor()
    const output = { title: "t", output: "raw", metadata: null }
    await hook({ tool: "read", sessionID: "s1", callID: "c1" }, output)
    assert.equal(output.output, "CAPPED")
    assert.equal(readFileSync(join(home, "argv"), "utf8"), "output_cap opencode ")
    const sent = JSON.parse(readFileSync(join(home, "capture.json"), "utf8"))
    assert.deepEqual(sent, { sessionID: "s1", callID: "c1", tool: "read", output: "raw" })
  })
})

test("a clean small result leaves the output untouched", async () => {
  await withRunner({ output: "ok\n" }, async () => {
    const hook = await hookFor()
    const output = { title: "t", output: "ok\n", metadata: null }
    await hook({ tool: "bash", sessionID: "s", callID: "c" }, output)
    assert.equal(output.output, "ok\n")
  })
})

test("a runner failure fails closed instead of passing output through", async () => {
  await withRunner("fail", async () => {
    const hook = await hookFor()
    const output = { title: "t", output: "raw", metadata: null }
    await assert.rejects(hook({ tool: "read", sessionID: "s", callID: "c" }, output), /failed closed/)
    assert.equal(output.output, "raw")
  })
})

test("a malformed runner reply fails closed", async () => {
  await withRunner({ output: 42 } as unknown as Reply, async () => {
    const hook = await hookFor()
    const output = { title: "t", output: "raw", metadata: null }
    await assert.rejects(hook({ tool: "read", sessionID: "s", callID: "c" }, output), /failed closed/)
  })
})
