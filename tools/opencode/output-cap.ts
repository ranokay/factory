import { spawn } from "node:child_process"
import { homedir } from "node:os"
import { join } from "node:path"

type ToolInput = { tool: string; sessionID: string; callID: string }
type ToolOutput = { title: string; output: string; metadata: unknown }
type CapResult = { output: string; warning?: string }

function failedClosed(): Error {
  return new Error("Factory output guard failed closed")
}

function runCap(input: ToolInput, output: string): Promise<CapResult> {
  return new Promise((resolve, reject) => {
    const runner = join(process.env.HOME || homedir(), ".agents", "tools", "run")
    const encoded = JSON.stringify({ sessionID: input.sessionID, callID: input.callID, tool: input.tool, output })
    const child = spawn(runner, ["output_cap", "opencode"], { detached: true, stdio: ["pipe", "pipe", "ignore"] })
    let stdout = ""
    let settled = false
    // The runner may exit while a descendant still holds stdout, so kill the whole group.
    const killGroup = () => {
      try {
        if (child.pid) process.kill(-child.pid, "SIGKILL")
        else child.kill("SIGKILL")
      } catch {
        child.kill("SIGKILL")
      }
    }
    const fail = () => {
      if (settled) return
      settled = true
      clearTimeout(timer)
      killGroup()
      reject(failedClosed())
    }
    const finish = (code: number | null) => {
      if (settled) return
      if (code !== 0) {
        fail()
        return
      }
      let result: Partial<CapResult>
      try {
        result = JSON.parse(stdout) as Partial<CapResult>
      } catch {
        fail()
        return
      }
      if (
        typeof result !== "object" ||
        result === null ||
        typeof result.output !== "string" ||
        (result.warning !== undefined && typeof result.warning !== "string")
      ) {
        fail()
        return
      }
      settled = true
      clearTimeout(timer)
      resolve(result as CapResult)
    }
    const timer = setTimeout(fail, 15000)
    child.stdout.setEncoding("utf8")
    child.stdout.on("data", (chunk: string) => {
      stdout += chunk
    })
    child.once("error", fail)
    child.once("close", finish)
    child.stdin.once("error", fail)
    child.stdin.end(encoded)
  })
}

export const FactoryOutputCapPlugin = async () => ({
  "tool.execute.after": async (input: ToolInput, output: ToolOutput) => {
    const result = await runCap(input, output.output)
    output.output = result.output
    if (result.warning) console.warn(result.warning)
  },
})

const plugin = {
  id: "factory-output-cap",
  server: FactoryOutputCapPlugin,
  setup: async (context: { tool?: { hook: (name: string, callback: (event: unknown) => Promise<void>) => Promise<unknown> } }) => {
    if (!context.tool?.hook) throw failedClosed()
    await context.tool.hook("execute.after", async (event) => {
      const { tool, sessionID, callID, output } = event as { tool: string; sessionID: string; callID: string; output: string }
      const result = await runCap({ tool, sessionID, callID }, output)
      ;(event as { output: string }).output = result.output
      if (result.warning) console.warn(result.warning)
    })
  },
}

export default plugin
