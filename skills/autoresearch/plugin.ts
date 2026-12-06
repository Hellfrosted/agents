import { Plugin, Skill } from "@opencode/plugin";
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
  },
});
