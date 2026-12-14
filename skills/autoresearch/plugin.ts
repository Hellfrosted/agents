import { Plugin, Skill } from "@opencode/plugin";
import { exec, spawnSync } from "node:child_process";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";

// Thin wiring shim: all engine logic lives in the Python MCP server
// (server.py, stdlib only). This file only registers that server, the
// skill, and the /autoresearch command with OpenCode, so the whole port
// installs with one command:
//   opencode plugin add opencode-autoresearch
// (or one "plugins": ["opencode-autoresearch"] line in opencode.json).
const here = (rel: string) => fileURLToPath(new URL(rel, import.meta.url));
const stripFrontmatter = (md: string) => md.replace(/^---\n[\s\S]*?\n---\n/, "");
const skillMd = stripFrontmatter(readFileSync(here("./SKILL.md"), "utf8"));
const commandMd = stripFrontmatter(readFileSync(here("./commands/autoresearch.md"), "utf8"));
const python = process.platform === "win32" ? "python" : "python3";

// --- Firecrawl CLI websearch provider -------------------------------------
// Shells out to the `firecrawl` CLI (globally installed `firecrawl-cli`
// package, or via npx). The CLI works keyless on its free tier, honors
// FIRECRAWL_API_KEY, and can point at a self-hosted instance via
// FIRECRAWL_API_URL — no Docker and no OpenCode search quota required.
const HAS_FIRECRAWL_CLI = (() => {
  try {
    const probe = process.platform === "win32" ? "where" : "which";
    return spawnSync(probe, ["firecrawl"], { stdio: "ignore" }).status === 0;
  } catch {
    return false;
  }
})();

function parseFirecrawlText(text: string) {
  const lines = text.split("\n");
  const results: { url: string; title: string; content: string; time: Record<string, never> }[] = [];
  const urlAt = (i: number) => (i < lines.length ? lines[i].match(/^\s+URL:\s*(\S+)/) : null);
  let i = 0;
  while (i < lines.length - 1) {
    const urlMatch = urlAt(i + 1);
    if (!urlMatch) {
      i++;
      continue;
    }
    const title = lines[i].trim();
    const body: string[] = [];
    i += 2;
    while (i < lines.length) {
      const nextIsTitle = lines[i].trim() !== "" && !/^\s/.test(lines[i]) && urlAt(i + 1);
      if (nextIsTitle) break;
      if (!/^\s+(Category|Source|Published):/.test(lines[i])) {
        body.push(lines[i].replace(/^  /, ""));
      }
      i++;
    }
    results.push({ url: urlMatch[1], title, content: body.join("\n").trim().slice(0, 2000), time: {} });
  }
  return results;
}

function runFirecrawlSearch(query: string, signal?: AbortSignal): Promise<ReturnType<typeof parseFirecrawlText>> {
  return new Promise((resolve, reject) => {
    const safeQuery = query.replace(/["`$\\\r\n&|<>^%]/g, " ").trim();
    const base = HAS_FIRECRAWL_CLI ? "firecrawl" : "npx -y firecrawl-cli@latest";
    const cmd = `${base} search "${safeQuery}" --limit 10`;
    exec(cmd, { timeout: 90000, signal, maxBuffer: 8 * 1024 * 1024 }, (error, stdout) => {
      if (error && !stdout) {
        reject(new Error(`firecrawl CLI failed: ${error.message}`));
        return;
      }
      const results = parseFirecrawlText(stdout || "");
      if (results.length === 0) {
        reject(new Error("Firecrawl CLI returned no results"));
        return;
      }
      resolve(results);
    });
  });
}

export default Plugin.define({
  id: "autoresearch",
  async setup(ctx) {
    await ctx.mcp.transform((editor) => {
      editor.set("autoresearch", {
        type: "local",
        protocol: "legacy",
        codemode: false,
        command: [python, here("./server.py")],
      });
    });

    await ctx.skill.transform((editor) => {
      editor.add({
        id: Skill.ID.make("autoresearch"),
        name: Skill.Name.make("autoresearch"),
        description:
          "Set up and run an autonomous experiment loop for any optimization target in OpenCode (pi-autoresearch v2.4-compatible). Use when asked to run autoresearch, optimize something in a loop, or pause/resume/finalize/clear/export an autoresearch session.",
        path: Skill.Info.fields.path.make(here("./SKILL.md")),
        content: skillMd,
      });
    });

    await ctx.command.transform((editor) => {
      editor.add({
        name: "autoresearch",
        description: "Start, resume, pause, finalize, clear, export, or configure an autoresearch session",
        execute: async ({ sessionID, prompt, delivery }) => {
          const body = commandMd.replaceAll("$ARGUMENTS", prompt.text ?? "");
          await ctx.session.prompt({ ...prompt, sessionID, text: body, delivery });
        },
      });
    });

    // Default web search backed by the local Firecrawl CLI: no API key or
    // quota required (keyless free tier); FIRECRAWL_API_KEY / FIRECRAWL_API_URL
    // are honored when set. Fixes the built-in providers' HTTP 402 with no
    // search credential configured.
    await ctx.websearch.transform((editor) => {
      editor.add({
        id: "firecrawl-cli",
        name: "Firecrawl CLI (local)",
        execute: async ({ query }, { signal }) => runFirecrawlSearch(query, signal),
      });
      editor.default.set("firecrawl-cli");
    });
  },
});
