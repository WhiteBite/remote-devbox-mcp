#!/usr/bin/env node
// devbox-session — журнал сессий агента внутри проекта (.devbox/sessions/).
//
// Зачем: агент заходит на devbox из множества разрозненных разговоров без
// памяти между ними. Этот CLI — единственная память, которая переживает
// смену диалога, модели и даже самого агента: чекпоинты лежат файлами в
// репозитории проекта, читаются человеком и любым tooling'ом без MCP.
//
// Печен в toolbox-образ (/usr/local/bin/devbox-session): агент вызывает
// через обычный тул bash моста, никаких новых портов и токенов не нужно.
// Zero-dep, node >= 18; весь git — best effort через execFileSync (argv,
// никогда shell-строки с пользовательским вводом).
//
// Команды:
//   bootstrap  — дайджест для старта сессии: последние чекпоинты + что
//                изменилось в git с последнего из них.
//   checkpoint — записать чекпоинт (JSONL-индекс + markdown на чекпоинт,
//                git-состояние захватывается автоматически).
//   list       — машинно-читаемый список чекпоинтов.
//   lint       — проверка целостности журнала (не-zero exit при ошибках).

import { execFileSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import crypto from "node:crypto";

const CAPS = { summary: 2000, item: 500, items: 50, files: 100, dirty: 50, log: 20 };
const INDEX = "index.jsonl";

function fail(msg) {
  process.stderr.write(`devbox-session: ${msg}\n`);
  process.exit(2);
}

function parseArgs(argv) {
  const out = { _: [] };
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (!a.startsWith("--")) { out._.push(a); continue; }
    const key = a.slice(2);
    const next = argv[i + 1];
    if (next === undefined || next.startsWith("--")) {
      out[key] = true;
    } else {
      out[key] = next;
      i++;
    }
  }
  return out;
}

function splitList(value) {
  if (!value || value === true) return [];
  return String(value)
    .split(/[;\n]/)
    .map((s) => s.trim())
    .filter(Boolean)
    .slice(0, CAPS.items)
    .map((s) => s.slice(0, CAPS.item));
}

function capText(value, cap) {
  return String(value ?? "").slice(0, cap);
}

function slugify(text) {
  const slug = text
    .toLowerCase()
    .replace(/[^\p{Letter}\p{Number}]+/gu, "-")
    .replace(/^-+|-+$/g, "")
    .slice(0, 40);
  return slug || "checkpoint";
}

function stateDir(root) {
  return path.join(root, ".devbox", "sessions");
}

function git(root, args, cap = 64000) {
  try {
    return execFileSync("git", args, {
      cwd: root,
      encoding: "utf8",
      stdio: ["ignore", "pipe", "ignore"],
      timeout: 10000,
      maxBuffer: cap,
    }).trimEnd();
  } catch {
    return null;
  }
}

function gitState(root) {
  const head = git(root, ["rev-parse", "HEAD"]);
  if (!head) return null;
  const branch = git(root, ["rev-parse", "--abbrev-ref", "HEAD"]) || "";
  const porcelain = git(root, ["status", "--porcelain"]) || "";
  const dirty = porcelain
    .split("\n")
    .filter(Boolean)
    .slice(0, CAPS.dirty)
    .map((line) => line.slice(3).trim());
  return { branch, head, dirty, dirty_total: porcelain.split("\n").filter(Boolean).length };
}

function readIndex(root) {
  const file = path.join(stateDir(root), INDEX);
  let text;
  try {
    text = fs.readFileSync(file, "utf8");
  } catch {
    return [];
  }
  const out = [];
  for (const line of text.split("\n")) {
    if (!line.trim()) continue;
    try {
      out.push(JSON.parse(line));
    } catch {
      // битые строки не роняют журнал — lint их покажет
    }
  }
  return out;
}

function sinceLastCheckpoint(root, entries) {
  const last = entries[entries.length - 1];
  if (!last?.git?.head) return null;
  const head = last.git.head;
  // cat-file -e выходит не-zero, если объекта нет; execFileSync бросит → null
  // <sha>^{commit} выходит не-zero, если объекта нет в odb — надёжный exists
  const exists = git(root, ["rev-parse", "--verify", `${head}^{commit}`]) !== null;
  const commits = exists
    ? (git(root, ["log", "--oneline", `${head}..HEAD`, "-n", String(CAPS.log)]) || "").split("\n").filter(Boolean)
    : [];
  const diffstat = exists ? git(root, ["diff", "--stat", `${head}..HEAD`], 32000) : null;
  return {
    base: head,
    base_missing: !exists,
    commits,
    diffstat: diffstat || "",
    note: exists ? null : "точка последнего чекпоинта ушла из истории (rebase/reset?) — сравнение невозможно",
  };
}

function cmdCheckpoint(args) {
  const root = path.resolve(String(args.root || process.cwd()));
  const summary = capText(args.summary, CAPS.summary);
  if (!summary) fail("checkpoint требует --summary");
  const dir = stateDir(root);
  fs.mkdirSync(dir, { recursive: true });

  const now = new Date();
  const ts = now.toISOString();
  const stamp = ts.replace(/[-:]/g, "").replace(/\..*/, "").replace("T", "-");
  const id = `${stamp}-${crypto.randomBytes(2).toString("hex")}`;
  const entry = {
    v: 1,
    id,
    ts,
    session: args.session && args.session !== true ? capText(args.session, 120) : null,
    tag: args.tag && args.tag !== true ? capText(args.tag, 80) : null,
    summary,
    done: splitList(args.done),
    next: splitList(args.next),
    blockers: splitList(args.blockers),
    files: splitList(args.files).slice(0, CAPS.files),
    git: gitState(root),
  };

  const entries = readIndex(root);
  const delta = sinceLastCheckpoint(root, entries);

  fs.appendFileSync(path.join(dir, INDEX), JSON.stringify(entry) + "\n", "utf8");

  const day = ts.slice(0, 10);
  const dayDir = path.join(dir, day);
  fs.mkdirSync(dayDir, { recursive: true });
  const md = renderMarkdown(entry, delta);
  const mdPath = path.join(dayDir, `${id}-${slugify(summary)}.md`);
  fs.writeFileSync(mdPath, md, "utf8");

  ensureReadme(dir);
  process.stdout.write(JSON.stringify({ ok: true, id, file: path.relative(root, mdPath) }) + "\n");
}

function renderMarkdown(entry, delta) {
  const lines = [];
  lines.push(`# ${entry.summary}`);
  lines.push("");
  lines.push(`- ts: ${entry.ts}`);
  if (entry.session) lines.push(`- session: ${entry.session}`);
  if (entry.tag) lines.push(`- tag: ${entry.tag}`);
  if (entry.git) {
    lines.push(`- git: ${entry.git.branch} @ ${entry.git.head.slice(0, 12)} (dirty: ${entry.git.dirty_total})`);
  }
  const section = (title, items) => {
    if (!items.length) return;
    lines.push("", `## ${title}`, "");
    for (const item of items) lines.push(`- ${item}`);
  };
  section("Done", entry.done);
  section("Next", entry.next);
  section("Blockers", entry.blockers);
  if (entry.files.length) {
    lines.push("", "## Files", "");
    for (const f of entry.files) lines.push(`- \`${f}\``);
  }
  if (entry.git?.dirty?.length) {
    lines.push("", "## Dirty at checkpoint", "");
    for (const f of entry.git.dirty) lines.push(`- ${f}`);
  }
  if (delta) {
    lines.push("", "## Since previous checkpoint", "");
    if (delta.base_missing) {
      lines.push(`- ${delta.note}`);
    } else {
      for (const c of delta.commits) lines.push(`- ${c}`);
      if (delta.diffstat) lines.push("", "```", delta.diffstat, "```");
    }
  }
  lines.push("");
  return lines.join("\n");
}

function ensureReadme(dir) {
  const file = path.join(dir, "README.md");
  if (fs.existsSync(file)) return;
  fs.writeFileSync(
    file,
    [
      "# .devbox/sessions — журнал сессий агента",
      "",
      "Чекпоинты прогресса, писанные агентом через `devbox-session checkpoint`.",
      "index.jsonl — машинный индекс (по строке на чекпоинт), папки по датам —",
      "markdown для человека. Каталог можно коммитить (контекст путешествует",
      "вместе с репо) или gitignore'ить — на работу tooling'а не влияет.",
      "",
    ].join("\n"),
    "utf8",
  );
}

function cmdBootstrap(args) {
  const root = path.resolve(String(args.root || process.cwd()));
  const limit = Number.isInteger(+args.limit) ? +args.limit : 5;
  const entries = readIndex(root);
  const now = gitState(root);
  const out = [];
  out.push("# devbox session bootstrap");
  out.push(`root: ${root}`);
  out.push(`checkpoints total: ${entries.length}`);
  if (now) {
    out.push(`git now: ${now.branch} @ ${now.head.slice(0, 12)} (dirty: ${now.dirty_total})`);
  } else {
    out.push("git now: не git-репозиторий или git недоступен");
  }
  if (!entries.length) {
    out.push("");
    out.push("Журнал пуст — это первая сессия. В конце запиши чекпоинт:");
    out.push('  devbox-session checkpoint --summary "что сделано" --done "…" --next "…"');
  } else {
    const recent = entries.slice(-limit);
    out.push("");
    out.push(`## Последние ${recent.length} чекпоинта (из ${entries.length})`);
    for (const e of recent) {
      out.push("");
      out.push(`### ${e.ts} — ${e.summary}`);
      if (e.git) out.push(`git: ${e.git.branch} @ ${e.git.head.slice(0, 12)}`);
      if (e.next?.length) out.push(`next: ${e.next.join("; ")}`);
      if (e.blockers?.length) out.push(`blockers: ${e.blockers.join("; ")}`);
    }
    const delta = sinceLastCheckpoint(root, entries);
    if (delta) {
      out.push("");
      out.push("## С последнего чекпоинта");
      if (delta.base_missing) {
        out.push(delta.note);
      } else {
        if (delta.commits.length) {
          out.push("коммиты:");
          for (const c of delta.commits) out.push(`- ${c}`);
        } else {
          out.push("новых коммитов нет");
        }
      }
    }
    if (now?.dirty?.length) {
      out.push("");
      out.push("## Незакоммиченное сейчас");
      for (const f of now.dirty) out.push(`- ${f}`);
      if (now.dirty_total > now.dirty.length) out.push(`- … и ещё ${now.dirty_total - now.dirty.length}`);
    }
  }
  process.stdout.write(out.join("\n") + "\n");
}

function cmdList(args) {
  const root = path.resolve(String(args.root || process.cwd()));
  const limit = Number.isInteger(+args.limit) ? +args.limit : 20;
  const entries = readIndex(root).slice(-limit);
  process.stdout.write(JSON.stringify(entries, null, 2) + "\n");
}

function cmdLint(args) {
  const root = path.resolve(String(args.root || process.cwd()));
  const dir = stateDir(root);
  const errors = [];
  const file = path.join(dir, INDEX);
  if (!fs.existsSync(file)) {
    process.stdout.write("devbox-session lint: журнала нет — нечего проверять\n");
    return;
  }
  const lines = fs.readFileSync(file, "utf8").split("\n").filter((l) => l.trim());
  const required = ["v", "id", "ts", "summary"];
  lines.forEach((line, i) => {
    let entry;
    try {
      entry = JSON.parse(line);
    } catch {
      errors.push(`${INDEX}:${i + 1}: невалидный JSON`);
      return;
    }
    for (const key of required) {
      if (!(key in entry)) errors.push(`${INDEX}:${i + 1}: нет поля ${key}`);
    }
    if (entry.summary && entry.summary.length > CAPS.summary) {
      errors.push(`${INDEX}:${i + 1}: summary длиннее ${CAPS.summary}`);
    }
  });
  if (errors.length) {
    for (const e of errors) process.stderr.write(`lint: ${e}\n`);
    process.exit(1);
  }
  process.stdout.write(`devbox-session lint: ok (${lines.length} чекпоинтов)\n`);
}

function main() {
  const [cmd, ...rest] = process.argv.slice(2);
  const args = parseArgs(rest);
  switch (cmd) {
    case "checkpoint":
      return cmdCheckpoint(args);
    case "bootstrap":
      return cmdBootstrap(args);
    case "list":
      return cmdList(args);
    case "lint":
      return cmdLint(args);
    default:
      process.stderr.write(
        "devbox-session <bootstrap|checkpoint|list|lint> — журнал сессий агента в .devbox/sessions/\n",
      );
      process.exit(cmd ? 2 : 0);
  }
}

main();
