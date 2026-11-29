#!/usr/bin/env node
"use strict";

const fs = require("fs");
const path = require("path");
const os = require("os");

const repoRoot = path.resolve(__dirname, "..");

const ITEMS = {
  "mineru-pdf-router": {
    kind: "plugin",
    source: path.join(repoRoot, "mineru-pdf-router"),
    category: "Productivity",
  },
  "opencode-delegator": {
    kind: "plugin",
    source: path.join(repoRoot, "opencode-delegator"),
    category: "Productivity",
  },
  "codex-study-mode": {
    kind: "skill",
    source: path.join(repoRoot, "codex-study-mode"),
  },
  "python-project-design": {
    kind: "skill",
    source: path.join(repoRoot, "project-storage", "python-project-design"),
  },
  "react-frontend-design": {
    kind: "skill",
    source: path.join(repoRoot, "project-storage", "react-frontend-design"),
  },
  "codex-delegator": {
    kind: "antigravity-plugin",
    source: path.join(repoRoot, "codex-delegator"),
  },
};

const DEFAULT_ITEMS = Object.keys(ITEMS);

function usage(exitCode = 0) {
  const out = exitCode === 0 ? process.stdout : process.stderr;
  out.write(`Usage:
  agents-extension install [all|item...] [--dry-run] [--codex-home <path>] [--marketplace-root <path>] [--antigravity-home <path>]
  agents-extension uninstall <all|item...> [--dry-run] [--codex-home <path>] [--marketplace-root <path>] [--antigravity-home <path>]
  agents-extension list

Items:
  mineru-pdf-router
  opencode-delegator
  codex-study-mode
  python-project-design
  react-frontend-design
  codex-delegator

Examples:
  npx github:Zzzaurak/Agents-extension install all
  npx github:Zzzaurak/Agents-extension install mineru-pdf-router codex-study-mode
  npx github:Zzzaurak/Agents-extension install codex-delegator
  npx github:Zzzaurak/Agents-extension install all --codex-home ~/.codex --antigravity-home ~/.gemini/config
`);
  process.exit(exitCode);
}

function expandHome(value) {
  if (!value) {
    return value;
  }
  if (value === "~") {
    return os.homedir();
  }
  if (value.startsWith("~/")) {
    return path.join(os.homedir(), value.slice(2));
  }
  return value;
}

function parseArgs(argv) {
  const [command, ...args] = argv;
  const options = {
    dryRun: false,
    codexHome: process.env.CODEX_HOME || path.join(os.homedir(), ".codex"),
    marketplaceRoot: process.env.CODEX_PLUGIN_MARKETPLACE_HOME || path.join(os.homedir(), ".agents", "plugins"),
    antigravityHome: process.env.ANTIGRAVITY_CONFIG_HOME || path.join(os.homedir(), ".gemini", "config"),
    items: [],
  };
  const pathFlags = new Map([
    ["--codex-home", "codexHome"],
    ["--marketplace-root", "marketplaceRoot"],
    ["--antigravity-home", "antigravityHome"],
  ]);

  while (args.length) {
    const arg = args.shift();
    if (arg === "--help" || arg === "-h") {
      usage();
    }
    if (arg === "--dry-run") {
      options.dryRun = true;
      continue;
    }
    const equals = arg.indexOf("=");
    const flag = equals === -1 ? arg : arg.slice(0, equals);
    if (pathFlags.has(flag)) {
      const value = equals === -1 ? args.shift() : arg.slice(equals + 1);
      if (!value?.trim() || (equals === -1 && value.startsWith("-"))) {
        throw new Error(`${flag} requires a non-empty path.`);
      }
      options[pathFlags.get(flag)] = value;
    } else if (arg.startsWith("-")) {
      throw new Error(`Unknown option: ${arg}`);
    } else {
      options.items.push(arg);
    }
  }
  for (const key of pathFlags.values()) {
    if (!options[key].trim()) {
      throw new Error(`Empty path: ${key}`);
    }
    options[key] = path.resolve(expandHome(options[key]));
  }
  return { command, options };
}

function selectedItems(rawItems, uninstall) {
  if (uninstall && !rawItems.length) {
    throw new Error("uninstall requires all or one or more item names.");
  }
  for (const item of rawItems) {
    if (item !== "all" && !Object.prototype.hasOwnProperty.call(ITEMS, item)) {
      throw new Error(`Unknown item: ${item}`);
    }
  }
  return !rawItems.length || rawItems.includes("all") ? DEFAULT_ITEMS : [...new Set(rawItems)];
}

function statIfExists(filePath) {
  try {
    return fs.lstatSync(filePath);
  } catch (error) {
    if (error.code === "ENOENT") {
      return null;
    }
    throw error;
  }
}

function canonical(filePath) {
  if (statIfExists(filePath)) {
    return fs.realpathSync(filePath);
  }
  return path.join(canonical(path.dirname(filePath)), path.basename(filePath));
}

function contains(parent, child) {
  const relative = path.relative(parent, child);
  return !relative || (!path.isAbsolute(relative) && relative !== ".." && !relative.startsWith(`..${path.sep}`));
}

function shouldSkip(name) {
  return [".DS_Store", "__pycache__", ".git", "node_modules"].includes(name)
    || name.endsWith(".pyc");
}

function copyEntries(source, target) {
  for (const entry of fs.readdirSync(source, { withFileTypes: true })) {
    if (shouldSkip(entry.name)) {
      continue;
    }
    const from = path.join(source, entry.name);
    const to = path.join(target, entry.name);
    if (entry.isDirectory()) {
      fs.mkdirSync(to);
      copyEntries(from, to);
    } else if (entry.isFile()) {
      fs.copyFileSync(from, to, fs.constants.COPYFILE_EXCL);
      fs.chmodSync(to, fs.statSync(from).mode & 0o777);
    } else {
      throw new Error(`Unsupported source entry: ${from}`);
    }
  }
}

function identify(directory, kind) {
  if (kind === "skill") {
    const text = fs.readFileSync(path.join(directory, "SKILL.md"), "utf8");
    const frontMatter = /^---\r?\n([\s\S]*?)^---\s*$/m.exec(text);
    return frontMatter && /^name:\s*([a-z0-9-]+)\s*$/m.exec(frontMatter[1])?.[1];
  }
  const manifest = kind === "plugin" ? ".codex-plugin/plugin.json" : "plugin.json";
  return JSON.parse(fs.readFileSync(path.join(directory, manifest), "utf8")).name;
}

function validateBundle(directory, name, kind) {
  if (!fs.statSync(directory).isDirectory() || identify(directory, kind) !== name) {
    throw new Error(`Invalid ${kind} bundle for ${name}: ${directory}`);
  }
  if (name === "codex-delegator") {
    const skill = "skills/codex-delegator";
    const required = [
      "assets/logo.svg", "README.md", "rules/AGENTS.md",
      `${skill}/SKILL.md`, `${skill}/references/prompt-contract.md`,
      `${skill}/references/translation-guide.md`, `${skill}/resources/codex_report.schema.json`,
      ...["codex_bridge.py", "codex_process.py", "session_store.py", "git_evidence.py"].map(file => `${skill}/scripts/${file}`),
    ];
    for (const file of required) {
      if (!statIfExists(path.join(directory, file))?.isFile()) {
        throw new Error(`Bundle is missing ${file}: ${directory}`);
      }
    }
    JSON.parse(fs.readFileSync(path.join(directory, skill, "resources", "codex_report.schema.json"), "utf8"));
  }
}

function targets(names, options) {
  const parent = path.dirname(options.marketplaceRoot);
  const projectRoot = path.basename(options.marketplaceRoot) === "plugins" && path.basename(parent) === ".agents"
    ? path.dirname(parent) : options.marketplaceRoot;
  const roots = {
    plugin: path.join(projectRoot, "plugins"),
    skill: path.join(options.codexHome, "skills"),
    "antigravity-plugin": path.join(options.antigravityHome, "plugins"),
  };
  return names.map(name => ({
    name,
    ...ITEMS[name],
    target: path.join(roots[ITEMS[name].kind], name),
  }));
}

function checkTarget(operation, uninstall) {
  const { target, source, name, kind } = operation;
  const existing = statIfExists(target);
  if (!source) {
    if (existing && !existing.isFile()) {
      throw new Error(`Marketplace target is not a regular file: ${target}`);
    }
    return;
  }
  if (existing && !existing.isDirectory()) {
    throw new Error(`Install target is not a real directory: ${target}`);
  }
  if (statIfExists(source)) {
    const from = canonical(source);
    const to = canonical(target);
    if (contains(from, to) || contains(to, from)) {
      throw new Error(`Source and target overlap: ${from} and ${to}`);
    }
  }
  if (!uninstall) {
    validateBundle(source, name, kind);
  }
  if (existing && identify(target, kind) !== name) {
    throw new Error(`Refusing to replace or remove an unrecognized item: ${target}`);
  }
}

function marketplaceUpdate(target, names, uninstall) {
  const exists = statIfExists(target);
  if (exists && !exists.isFile()) {
    throw new Error(`Marketplace target is not a regular file: ${target}`);
  }
  if (!exists && uninstall) {
    return undefined;
  }
  const marketplace = exists ? JSON.parse(fs.readFileSync(target, "utf8"))
    : { name: "personal", interface: { displayName: "Personal" }, plugins: [] };
  if (!marketplace || !Array.isArray(marketplace.plugins)) {
    throw new Error(`Invalid marketplace catalog: ${target}`);
  }
  const local = entry => entry?.source?.source === "local" && entry.source.path === `./plugins/${entry.name}`;
  if (uninstall) {
    const filtered = marketplace.plugins.filter(entry => !names.includes(entry?.name) || !local(entry));
    if (filtered.length === marketplace.plugins.length) {
      return undefined;
    }
    marketplace.plugins = filtered;
  } else {
    for (const name of names) {
      const index = marketplace.plugins.findIndex(entry => entry?.name === name);
      if (index !== -1 && !local(marketplace.plugins[index])) {
        throw new Error(`Marketplace name already belongs to another source: ${name}`);
      }
      const entry = {
        ...marketplace.plugins[index],
        name,
        source: { source: "local", path: `./plugins/${name}` },
        policy: marketplace.plugins[index]?.policy || { installation: "AVAILABLE", authentication: "ON_INSTALL" },
        category: ITEMS[name].category || "Productivity",
      };
      if (index === -1) {
        marketplace.plugins.push(entry);
      } else {
        marketplace.plugins[index] = entry;
      }
    }
  }
  return `${JSON.stringify(marketplace, null, 2)}\n`;
}

function changeItems(options, uninstall) {
  const names = selectedItems(options.items, uninstall);
  const operations = targets(names, options);
  const pluginNames = operations.filter(operation => operation.kind === "plugin").map(operation => operation.name);
  const catalog = path.join(options.marketplaceRoot, "marketplace.json");
  const catalogOperation = pluginNames.length ? { target: catalog } : null;
  const considered = catalogOperation ? [...operations, catalogOperation] : operations;
  considered.forEach(operation => checkTarget(operation, uninstall));
  const installLock = considered.map(operation => canonical(operation.target)).sort();
  for (const [index, target] of installLock.entries()) {
    if (installLock.slice(index + 1).some(other => contains(target, other) || contains(other, target))) {
      throw new Error(`Overlapping install destinations: ${target}`);
    }
  }
  const plan = () => {
    const changes = operations.filter(operation => !uninstall || statIfExists(operation.target));
    if (catalogOperation) {
      const content = marketplaceUpdate(catalog, pluginNames, uninstall);
      if (content !== undefined) {
        changes.push({ ...catalogOperation, content });
      }
    }
    return changes;
  };
  if (options.dryRun) {
    for (const operation of plan()) {
      const action = operation.content !== undefined ? "write" : uninstall ? "remove" : "replace";
      console.log(`[dry-run] ${action} ${operation.target}${!uninstall && operation.source ? ` <- ${operation.source}` : ""}`);
    }
    return;
  }

  const locks = [];
  const staged = [];
  let preserveRecovery = false;
  try {
    for (const target of installLock) {
      fs.mkdirSync(path.dirname(target), { recursive: true });
      const lock = `${target}.agents-extension-lock`;
      try {
        fs.mkdirSync(lock, { mode: 0o700 });
      } catch (error) {
        if (error.code === "EEXIST") {
          throw new Error(`Another installer transaction is active or needs inspection: ${lock}`);
        }
        throw error;
      }
      locks.push(lock);
    }
    considered.forEach(operation => checkTarget(operation, uninstall));
    for (const operation of plan()) {
      const temp = fs.mkdtempSync(path.join(path.dirname(operation.target), ".agents-extension-"));
      const next = path.join(temp, "next");
      const backup = path.join(temp, "previous");
      const entry = { ...operation, temp, next, backup, moved: false, installed: false };
      staged.push(entry);
      if (operation.content !== undefined) {
        const previous = statIfExists(operation.target);
        fs.writeFileSync(next, operation.content, { mode: previous ? previous.mode & 0o777 : 0o600 });
      } else if (!uninstall) {
        fs.mkdirSync(next);
        copyEntries(operation.source, next);
        validateBundle(next, operation.name, operation.kind);
      }
    }
    for (const entry of staged) {
      if (statIfExists(entry.target)) {
        fs.renameSync(entry.target, entry.backup);
        entry.moved = true;
      }
      if (statIfExists(entry.next)) {
        fs.renameSync(entry.next, entry.target);
        entry.installed = true;
      }
    }
  } catch (error) {
    const rollbackErrors = [];
    for (const entry of staged.slice().reverse()) {
      try {
        if (entry.installed) {
          fs.renameSync(entry.target, entry.next);
        }
        if (entry.moved) {
          fs.renameSync(entry.backup, entry.target);
        }
      } catch (rollbackError) {
        rollbackErrors.push(`${entry.temp}: ${rollbackError.message}`);
      }
    }
    preserveRecovery = rollbackErrors.length > 0;
    if (preserveRecovery) {
      throw new Error(`${error.message}\nRollback needs manual recovery: ${rollbackErrors.join("; ")}\nLocks retained: ${locks.join(", ")}`);
    }
    throw error;
  } finally {
    for (const directory of preserveRecovery ? [] : [...staged.map(entry => entry.temp), ...locks.slice().reverse()]) {
      try {
        fs.rmSync(directory, { recursive: true, force: true });
      } catch (error) {
        console.error(`Cleanup failed for ${directory}: ${error.message}`);
      }
    }
  }
  const changedNames = staged.filter(entry => entry.name).map(entry => entry.name);
  console.log(changedNames.length ? `${uninstall ? "Uninstalled" : "Installed"}: ${changedNames.join(", ")}`
    : "No plugin or skill directories changed.");
  if (!uninstall) {
    for (const [kind, label] of [["skill", "Codex skills"], ["antigravity-plugin", "Antigravity plugins"]]) {
      const operation = operations.find(item => item.kind === kind);
      if (operation) {
        console.log(`${label}: ${path.dirname(operation.target)}`);
      }
    }
    if (catalogOperation) {
      console.log(`Plugin marketplace: ${catalog}`);
    }
  }
  if (uninstall && names.includes("codex-delegator")) {
    const cache = process.env.CODEX_DELEGATOR_STATE_DIR
      || path.join(process.env.XDG_CACHE_HOME || path.join(os.homedir(), ".cache"), "codex-delegator");
    console.log(`Codex history retained. Optional bridge cache: ${path.resolve(expandHome(cache))}`);
  }
}

function main() {
  const { command, options } = parseArgs(process.argv.slice(2));
  if (!command || command === "--help" || command === "-h") {
    usage();
  } else if (command === "list") {
    if (options.items.length || process.argv.length > 3) {
      throw new Error("list takes no options or item names.");
    }
    for (const [name, item] of Object.entries(ITEMS)) {
      console.log(`${name}\t${item.kind}`);
    }
  } else if (command === "install" || command === "uninstall") {
    changeItems(options, command === "uninstall");
  } else {
    usage(1);
  }
}

try {
  main();
} catch (error) {
  console.error(error instanceof Error ? error.message : String(error));
  process.exit(1);
}
