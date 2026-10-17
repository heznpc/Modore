#!/usr/bin/osascript -l JavaScript
ObjC.import("Foundation");

function unwrap(v) { return ObjC.unwrap(v); }
function env(name, fallback) {
  const v = $.NSProcessInfo.processInfo.environment.objectForKey(name);
  const value = v ? unwrap(v) : null;
  return value == null ? fallback : String(value);
}
function readText(path, maximumBytes) {
  const limit = Number(maximumBytes || (16 * 1024 * 1024));
  if (!$.NSFileManager.defaultManager.fileExistsAtPath(String(path || ""))) return "";
  const handle = $.NSFileHandle.fileHandleForReadingAtPath(path);
  if (!handle) return "";
  try {
    const data = handle.readDataOfLength(limit + 1);
    if (Number(data.length) > limit) return "";
    const value = $.NSString.alloc.initWithDataEncoding(data, $.NSUTF8StringEncoding);
    return value ? unwrap(value) : "";
  } finally {
    try { handle.closeFile; } catch (_) {}
  }
}
function writeText(path, text) {
  return !!$(text).writeToFileAtomicallyEncodingError(path, true, $.NSUTF8StringEncoding, null);
}
function writeRequiredText(path, text) {
  if (!writeText(path, text)) throw new Error("검사 결과를 안전하게 기록하지 못했습니다: " + path);
}
function readJson(path, fallback, maximumBytes) {
  try { return JSON.parse(readText(path, maximumBytes)); } catch (e) { return fallback; }
}
function pathExists(path) {
  return !!$.NSFileManager.defaultManager.fileExistsAtPath(String(path || ""));
}
function run(cmd) {
  const app = Application.currentApplication();
  app.includeStandardAdditions = true;
  try { return app.doShellScript(cmd); } catch (e) { return ""; }
}
function runCurlWithSecretHeader(url, apiKey) {
  if (!/^[A-Fa-f0-9]{64}$/.test(String(apiKey || ""))) return "";
  const task = $.NSTask.alloc.init;
  const input = $.NSPipe.pipe;
  const output = $.NSPipe.pipe;
  task.launchPath = "/usr/bin/curl";
  task.arguments = $(["-q", "-sS", "--max-time", "15", "--config", "-", "-w", "\\n%{http_code}", url]);
  task.standardInput = input;
  task.standardOutput = output;
  task.standardError = $.NSFileHandle.fileHandleWithNullDevice;
  try {
    task.launch;
    // curl --config quoted-value syntax uses a literal leading double quote. An
    // extra backslash here made curl parse the value as unquoted (starting with
    // a backslash) and drop the header, so every VT lookup returned 401.
    const config = "header = \"x-apikey: " + apiKey + "\"\nheader = \"accept: application/json\"\n";
    input.fileHandleForWriting.writeData($(config).dataUsingEncoding($.NSUTF8StringEncoding));
    input.fileHandleForWriting.closeFile;
    // Drain while curl is running so a response larger than the pipe buffer
    // cannot deadlock the producer and this synchronous JXA caller.
    const data = output.fileHandleForReading.readDataToEndOfFile;
    task.waitUntilExit;
    if (task.terminationStatus !== 0) return "";
    const text = $.NSString.alloc.initWithDataEncoding(data, $.NSUTF8StringEncoding);
    return text ? unwrap(text) : "";
  } catch (e) {
    try { input.fileHandleForWriting.closeFile; } catch (_) {}
    return "";
  }
}
function tmp(name) { return readText(TMP_DIR + "/" + name); }
function basename(path) { return String(path || "").split("/").filter(Boolean).pop() || String(path || ""); }
function round1(n) { return Math.round(Number(n || 0) * 10) / 10; }
function kbToGb(kb) { return round1(Number(kb || 0) / 1048576); }
function appKbToGb(kb) { return Math.round((Number(kb || 0) / 1048576) * 10000) / 10000; }
function uniqueStorageTotal(items) {
  const roots = [];
  let total = 0;
  (items || [])
    .filter(item => item && item.measureStatus !== "timed_out" && Number(item.sizeGB || 0) > 0 && item.path)
    .slice()
    .sort((a, b) => String(a.path).length - String(b.path).length)
    .forEach(item => {
      const path = String(item.path).replace(/\/+$/, "") || "/";
      const covered = roots.some(root => path === root || path.indexOf(root + "/") === 0);
      if (!covered) {
        roots.push(path);
        total += Number(item.sizeGB || 0);
      }
    });
  return round1(total);
}
function escapeShell(s) { return "'" + String(s).replace(/'/g, "'\\''") + "'"; }
function isLocalIp(ip) {
  if (!ip) return true;
  if (/^(127\.|10\.|192\.168\.|::1|fe80|0\.0\.0\.0)/i.test(ip)) return true;
  const m = /^172\.(\d+)\./.exec(ip);
  return !!(m && Number(m[1]) >= 16 && Number(m[1]) <= 31);
}
function shouldSkipVt(path) {
  return !path || /^\/(System|usr\/lib|usr\/sbin|usr\/libexec|usr\/bin)\//.test(path);
}
function ensureDir(path) {
  run("/bin/mkdir -p " + escapeShell(path));
}
function homeDir() { return unwrap($.NSHomeDirectory()); }
function sha256(path) {
  const out = run("/usr/bin/shasum -a 256 " + escapeShell(path) + " 2>/dev/null | /usr/bin/awk '{print $1}'");
  return /^[a-f0-9]{64}$/i.test(out.trim()) ? out.trim().toLowerCase() : "";
}
function vtLookup(config, disabled) {
  const cfg = Object.assign({}, (config || {}).virustotal || {});
  const envKey = env("VT_API_KEY", "");
  if (envKey) {
    cfg.apiKey = envKey;
  }
  const enabled = !!cfg.enabled && /^[A-Fa-f0-9]{64}$/.test(String(cfg.apiKey || "")) && !disabled;
  const cacheHours = Number(cfg.cacheHours || 48);
  const maxCalls = Number(cfg.maxCallsPerScan || 100);
  const cacheDir = homeDir() + "/Library/Caches/PC건강검진";
  const cachePath = cacheDir + "/vt-cache.json";
  ensureDir(cacheDir);
  let cache = readJson(cachePath, {}, 4 * 1024 * 1024);
  let calls = 0, lastCall = 0, skippedForBudget = 0;
  function save() {
    if (enabled) writeText(cachePath, JSON.stringify(cache, null, 2));
  }
  function cached(key) {
    const entry = cache[key];
    if (!entry) return null;
    const ageHours = (Date.now() - Date.parse(entry.cachedAt || "")) / 36e5;
    if (!Number.isFinite(ageHours) || ageHours > cacheHours) {
      delete cache[key];
      return null;
    }
    return entry.result;
  }
  function setCache(key, result) {
    cache[key] = { cachedAt: new Date().toISOString(), result };
    // Persist immediately, not just once at the very end of the whole scan
    // -- each call is already rate-limited to one per 16s, so this costs
    // nothing measurable against that, but it means a scan interrupted
    // mid-way (closed window, sleep, crash) keeps every hash it already
    // paid quota for instead of losing all of it.
    save();
  }
  function request(path) {
    if (!enabled) return null;
    if (calls >= maxCalls) {
      skippedForBudget += 1;
      return { error: "quota" };
    }
    const since = (Date.now() - lastCall) / 1000;
    if (lastCall && since < 16) run("/bin/sleep " + String(Math.ceil(16 - since)));
    lastCall = Date.now();
    calls += 1;
    const url = "https://www.virustotal.com/api/v3/" + path;
    const out = runCurlWithSecretHeader(url, cfg.apiKey);
    if (!out) return { error: "request_failed" };
    const lines = out.split(/\r?\n/);
    const code = lines.pop();
    const body = lines.join("\n");
    if (code === "404") return { notFound: true };
    if (code !== "200") return { error: "http_" + code };
    try { return { data: JSON.parse(body).data }; } catch (e) { return { error: "api_parse" }; }
  }
  function stats(attrs) {
    const s = (attrs || {}).last_analysis_stats || {};
    return {
      malicious: Number(s.malicious || 0),
      suspicious: Number(s.suspicious || 0),
      harmless: Number(s.harmless || 0),
      undetected: Number(s.undetected || 0)
    };
  }
  return {
    get enabled() { return enabled; },
    get calls() { return calls; },
    get skippedForBudget() { return skippedForBudget; },
    cacheHours,
    file(path) {
      if (!enabled || !path || shouldSkipVt(path)) return null;
      const h = sha256(path);
      if (!h) return null;
      const key = "file:" + h;
      const c = cached(key);
      if (c) return c;
      const r = request("files/" + h);
      if (!r) return null;
      if (r.error) return { status: r.error, hash: h };
      if (r.notFound) {
        const result = { status: "unknown", hash: h };
        setCache(key, result);
        return result;
      }
      const st = stats((r.data || {}).attributes || {});
      const result = Object.assign({ status: "ok", hash: h }, st, { totalEngines: st.malicious + st.suspicious + st.harmless + st.undetected });
      setCache(key, result);
      return result;
    },
    save
  };
}

function get(obj, path) {
  return String(path).split(".").reduce((cur, k) => (cur == null ? undefined : cur[k]), obj);
}
function format(tmpl, fact) {
  return String(tmpl || "").replace(/\{([^}]+)\}/g, (_, key) => {
    const v = get(fact, key);
    return v == null ? "?" : String(v);
  });
}
function splitCond(key) {
  const ops = ["iregex","regex","contains","startswith","exists","gte","gt","lte","lt","equals","in"];
  for (const op of ops) {
    const suffix = "." + op;
    if (key.endsWith(suffix)) return { path: key.slice(0, -suffix.length), op };
  }
  return { path: key, op: "equals" };
}
function match(op, expected, actual) {
  if (op === "exists") return expected ? actual != null : actual == null;
  if (actual == null) return false;
  if (op === "equals") return actual === expected;
  if (op === "iregex") return new RegExp(expected, "i").test(String(actual));
  if (op === "regex") return new RegExp(expected).test(String(actual));
  if (op === "contains") return String(actual).includes(String(expected));
  if (op === "startswith") return String(actual).startsWith(String(expected));
  if (op === "in") return Array.isArray(expected) && expected.some(x => x === actual);
  const a = Number(actual), e = Number(expected);
  if (!Number.isFinite(a) || !Number.isFinite(e)) return false;
  if (op === "gte") return a >= e;
  if (op === "gt") return a > e;
  if (op === "lte") return a <= e;
  if (op === "lt") return a < e;
  return false;
}
const riskPriority = { danger: 4, warning: 3, unknown: 2, safe: 1, info: 0 };
function mergeRisk(cur, next) {
  if (cur === "unknown") return next;
  return riskPriority[next] > riskPriority[cur] ? next : cur;
}

// 규칙/whitelist JSON이 손상되거나 사라지면 readJson처럼 조용히 []/{}로
// 대체하지 않는다 -- 그 카테고리의 판정 능력이 전부 사라진 것이므로, 나머지
// 필수 수집기와 같은 collection.issues 신호로 명시해 overall이 danger/warning
// 없이도 safe로 굴러떨어지지 않게 한다. readText는 파일이 없으면 빈 문자열을
// 주므로(예외 없이) "누락"과 "손상"이 자연히 같은 JSON.parse 실패 경로로 합류한다.
function loadJsonTracked(id, label, path, fallback, maximumBytes, issues) {
  try {
    return JSON.parse(readText(path, maximumBytes));
  } catch (e) {
    issues.push({ id, label, status: "failed", required: true, detail: String((e && e.message) || e) });
    return fallback;
  }
}

function whitelistIndex(whitelist) {
  const idx = {};
  for (const cat of ["system","browser","korean_common","banking_security","dev_tools","hardware","cloud"]) {
    const bucket = whitelist[cat] || {};
    for (const [name, info] of Object.entries(bucket)) {
      if (!name.startsWith("_")) idx[name.toLowerCase()] = Object.assign({ wl_category: cat }, info);
    }
  }
  return idx;
}
function loadRules(dir, issues) {
  return {
    process: loadJsonTracked("rule_process", "프로세스 규칙", env("PCH_PINNED_RULE_PROCESS", dir + "/process.json"), [], 4 * 1024 * 1024, issues),
    network: loadJsonTracked("rule_network", "네트워크 규칙", env("PCH_PINNED_RULE_NETWORK", dir + "/network.json"), [], 4 * 1024 * 1024, issues),
    autoruns: loadJsonTracked("rule_autoruns", "자동실행 규칙", env("PCH_PINNED_RULE_AUTORUNS", dir + "/autoruns.json"), [], 4 * 1024 * 1024, issues),
    defender: loadJsonTracked("rule_defender", "보안 기준선 규칙", env("PCH_PINNED_RULE_DEFENDER", dir + "/defender.json"), [], 4 * 1024 * 1024, issues),
    installs: loadJsonTracked("rule_installs", "설치 이력 규칙", env("PCH_PINNED_RULE_INSTALLS", dir + "/installs.json"), [], 4 * 1024 * 1024, issues)
  };
}
function ruleMatches(rule, fact) {
  for (const [key, expected] of Object.entries(rule.when || {})) {
    const c = splitCond(key);
    if (!match(c.op, expected, get(fact, c.path))) return false;
  }
  return true;
}
function classify(fact, category, rules, wl) {
  // Canonical semantics shared with scripts/rule_engine.py: whitelist maps
  // safe/safe-but-noisy -> safe and safe-but-concerning -> info; the process
  // name is looked up with and without its extension; notes accumulate,
  // dedupe, and join with " / " with a default when nothing matched.
  let risk = "unknown";
  const notes = [];
  const findings = [];
  if (category === "process" && fact.name) {
    const name = String(fact.name).toLowerCase();
    const base = name.replace(/\.[^.]+$/, "");
    const info = wl[name] || wl[base];
    if (info) {
      const stripped = `${info.vendor || ""} - ${info.desc || ""}`.replace(/^[ -]+|[ -]+$/g, "");
      if (info.risk === "safe") { risk = "safe"; notes.push(stripped); }
      else if (info.risk === "safe-but-noisy") { risk = "safe"; notes.push(`${info.desc || ""} (가끔 CPU 많이 씀)`); }
      else if (info.risk === "safe-but-concerning") { risk = "info"; notes.push(stripped); }
    }
  }
  for (const rule of (rules[category] || [])) {
    if (!ruleMatches(rule, fact)) continue;
    const then = rule.then || {};
    const newRisk = then.risk || "unknown";
    risk = mergeRisk(risk, newRisk);
    const renderedNote = then.note ? format(then.note, fact) : "";
    if (renderedNote && notes.indexOf(renderedNote) === -1) notes.push(renderedNote);
    if (then.finding) {
      // `{note}` in a finding template means this rule's own note. The merged
      // note does not exist yet here, so looking it up on the raw fact rendered
      // every finding detail with a leading "?".
      const findingFact = Object.assign({}, fact, { note: renderedNote });
      findings.push({
        level: newRisk,
        category: then.finding.category,
        title: format(then.finding.title, findingFact),
        detail: format(then.finding.detail, findingFact)
      });
    }
  }
  const note = notes.length ? notes.join(" / ") : "처음 보는 프로그램 - 확인 필요";
  return { risk, note, findings };
}
function applyRules(raw, rules, wl, loadIssues) {
  loadIssues = loadIssues || [];
  const result = Object.assign({}, raw, { findings: raw.findings || [], sections: {} });
  // privacyPermissions/devtoolUpdates carry no risk dimension of their own
  // (see their own section comments below) -- mapping them to "none" (a
  // category with no loaded rules) keeps them out of the "process" fallback,
  // where a package/client name could otherwise collide with a process
  // whitelist entry or a malware name.iregex pattern and get a fabricated
  // process verdict or, worse, a phantom finding.
  const map = { cpu: "process", backgroundCpu: "process", network: "network", listeningPorts: "process", autoruns: "autoruns", recentInstalls: "installs", privacyPermissions: "none", devtoolUpdates: "none" };
  // 한 프로세스가 여러 섹션에 등장할 수 있다. cpu와 backgroundCpu가 그렇다.
  // 이름으로 판정하는 규칙은 양쪽에서 발동해 같은 프로세스를 두 번 세고, 그중
  // 하나는 그 섹션에 없는 필드가 "?"로 남은 열화된 사본이 된다. 규칙을 억제하면
  // cpu에 안 잡히고 backgroundCpu에만 잡히는 프로세스의 탐지를 잃으므로, 규칙은
  // 그대로 두고 finding을 PID까지 포함해 중복 제거한다.
  const seenFindings = new Set();
  const collect = (finding, owner) => {
    const pid = owner && owner.pid_ !== undefined ? String(owner.pid_) : "";
    const key = [finding.level, finding.category, finding.title, pid].join("\u0000");
    if (seenFindings.has(key)) return;
    seenFindings.add(key);
    result.findings.push(finding);
  };
  for (const [name, facts] of Object.entries(raw.sections || {})) {
    if (Array.isArray(facts)) {
      const category = map[name] || "process";
      result.sections[name] = facts.map(f => {
        const cls = classify(f, category, rules, wl);
        cls.findings.forEach(finding => collect(finding, f));
        return Object.assign({}, f, { risk: cls.risk, note: cls.note });
      });
    } else if (name === "defender" || name === "macosSecurity") {
      const cls = classify(facts || {}, "defender", rules, wl);
      cls.findings.forEach(finding => collect(finding, facts));
      result.sections[name] = facts;
    } else {
      result.sections[name] = facts;
    }
  }
  const danger = result.findings.filter(f => f.level === "danger").length;
  const warning = result.findings.filter(f => f.level === "warning").length;
  // 규칙/whitelist 로드 실패는 collection_status.tsv(bash 수집기)와 출처가
  // 다르지만 결과에 미치는 영향은 같다 -- 판정 능력이 빠진 것이므로 같은
  // completeness 신호로 합류시킨다. 둘 중 하나라도 불완전하면 전체가 불완전.
  const baseCollection = result.collection || {
    sources: [], issues: [], complete: true,
    completedCount: 0, sourceCount: 0, completedRequiredCount: 0, requiredCount: 0
  };
  const mergedSources = (baseCollection.sources || []).concat(loadIssues);
  const mergedRequired = mergedSources.filter(s => s.required);
  const collectionComplete = mergedRequired.filter(s => s.status !== "ok").length === 0;
  result.collection = Object.assign({}, baseCollection, {
    status: collectionComplete ? "complete" : "incomplete",
    complete: collectionComplete,
    sources: mergedSources,
    issues: (baseCollection.issues || []).concat(loadIssues),
    completedCount: mergedSources.filter(s => s.status === "ok").length,
    sourceCount: mergedSources.length,
    completedRequiredCount: mergedRequired.filter(s => s.status === "ok").length,
    requiredCount: mergedRequired.length
  });
  const overall = danger ? "danger" : (warning ? "warning" : (collectionComplete ? "safe" : "incomplete"));
  const message = danger ? `긴급 확인 필요: ${danger} 건의 위험 신호가 발견되었습니다.` :
    warning ? `확인 권장: ${warning} 건의 항목을 살펴보세요.` :
      collectionComplete ? "현재 수집 범위에서 뚜렷한 이상 징후가 발견되지 않았습니다." :
        "필수 검사 일부를 완료하지 못해 안전 여부를 판단할 수 없습니다.";
  result.summary = {
    overall,
    dangerCount: danger,
    warningCount: warning,
    collectionComplete,
    message
  };
  return result;
}

function parseStorageDf(text) {
  const line = String(text || "").trim().split(/\r?\n/).filter(Boolean).pop() || "";
  const parts = line.trim().split(/\s+/);
  if (parts.length < 5) {
    // df produced no usable row (collection failed). Mark the volume as
    // unmeasured so downstream never treats freeGB:0 as a real measurement and
    // fabricates a "storage dropped" incident from it.
    return { mount: "", totalGB: 0, usedGB: 0, freeGB: 0, usePercent: 0, risk: "unknown", measured: false, note: "저장공간 정보를 읽지 못했습니다." };
  }
  const totalKb = Number(parts[1] || 0);
  const usedKb = Number(parts[2] || 0);
  const freeKb = Number(parts[3] || 0);
  const usePercent = Number(String(parts[4] || "0").replace("%", ""));
  const mount = parts.slice(5).join(" ") || "/";
  if (![totalKb, usedKb, freeKb, usePercent].every(Number.isFinite) || totalKb <= 0 ||
      usedKb < 0 || freeKb < 0 || freeKb > totalKb || usePercent < 0 || usePercent > 100) {
    return { mount, totalGB: 0, usedGB: 0, freeGB: 0, usePercent: 0, risk: "unknown", measured: false, note: "저장공간 정보를 읽지 못했습니다." };
  }
  const freeGB = kbToGb(freeKb);
  // Same unallocated-byte thresholds as ModoreDomain.StorageRecoveryPolicy.
  // Use the unrounded df value; percent-full is context, not a second verdict.
  const risk = freeKb < 5 * 1048576 ? "danger" : freeKb < 20 * 1048576 ? "warning" : "safe";
  const note = risk === "danger" ? "남은 공간이 매우 적습니다. 캐시/임시파일 후보를 먼저 확인하세요." :
    risk === "warning" ? "macOS 저장공간 막대 뒤에 숨은 큰 캐시와 개발 도구 구성요소를 검토하세요." :
    "저장공간 압박은 낮지만, macOS가 뭉뚱그린 항목의 정체를 확인할 수 있습니다.";
  return { mount, totalGB: kbToGb(totalKb), usedGB: kbToGb(usedKb), freeGB, freeBytes: freeKb * 1024, totalBytes: totalKb * 1024, usePercent, risk, measured: true, note };
}

function storageNote(kind, label) {
  if (kind === "project_residue") return "개발 프로젝트 안의 재생성 가능한 빌드 산출물입니다. git이 무시하고 macOS도 뭉뚱그려 눈에 잘 띄지 않지만, 공식 clean 명령으로 안전하게 비워집니다.";
  if (kind === "cache") return "재생성 가능한 캐시입니다. 삭제 전 관련 앱/빌드 도구를 종료하고, 재다운로드 시간이 생길 수 있음을 감안하세요.";
  if (kind === "temp") return "임시파일입니다. 실행 중인 앱이 잡고 있을 수 있으므로 오래된 항목 위주로 정리하세요.";
  if (kind === "trash") return "휴지통입니다. 복구할 파일이 없을 때 비우면 즉시 공간을 회수할 수 있습니다.";
  if (kind === "build_cache") return "Xcode 빌드 산출물입니다. 프로젝트 재빌드 시간이 늘 수 있지만 보통 재생성 가능합니다.";
  if (kind === "archive") return "Xcode 보관 빌드입니다. 배포/증빙에 필요한 아카이브인지 확인한 뒤 정리하세요.";
  if (kind === "simulator_devices") return "iOS Simulator 기기 데이터입니다. 현재 개발 대상 기기는 남기고 불필요한 기기만 삭제하세요.";
  if (kind === "simulator_cache") return "CoreSimulator 캐시입니다. 실행 중인 Simulator/Xcode를 닫고 정리하는 편이 안전합니다.";
  if (kind === "simulator_runtime") return "iOS Simulator 런타임 자산입니다. 앱 검증에 필요한 런타임이면 삭제하지 마세요.";
  if (kind === "android_sdk") return "Android SDK 루트입니다. 모바일 Android 빌드에 필요할 수 있어 통째 삭제하지 마세요.";
  if (kind === "android_component" && /system images|emulator/i.test(label || "")) return "Android Emulator 구성요소입니다. 에뮬레이터 QA를 하지 않는다면 정리 후보가 될 수 있습니다.";
  if (kind === "android_component" && /NDK/i.test(label || "")) return "Android NDK입니다. React Native/Flutter 네이티브 빌드가 특정 버전을 요구할 수 있습니다.";
  if (kind === "android_component") return "Android 빌드 구성요소입니다. compileSdk/build-tools 요구 버전을 확인한 뒤 정리하세요.";
  if (kind === "toolchain") return "언어 런타임/패키지 도구체인입니다. 여러 프로젝트가 공유할 수 있으므로 버전 의존성을 확인하세요.";
  if (kind === "chrome_clone") return "Chrome 앱 번들 code-sign 임시 clone입니다. Chrome/브라우저 자동화가 실행 중이면 현재 사용 중인 항목이 있을 수 있습니다.";
  if (kind === "ai_vm_cache") return "Claude Cowork/로컬 에이전트용 VM 이미지입니다. 세션 기록과 분리된 재생성 가능 런타임이지만 Claude를 완전히 종료한 뒤 정리하세요.";
  if (kind === "ai_cache") return "AI 개발 도구 런타임/임시 캐시입니다. 삭제하면 다음 실행 때 다시 받을 수 있습니다.";
  if (kind === "ai_review" && /Codex/i.test(label || "") && /state/i.test(label || "")) return "Codex 내부 상태 SQLite DB입니다. 세션 jsonl은 아니지만 Codex 동작 상태를 저장하므로 실행 중 삭제하지 말고 앱 종료 후 검토하세요.";
  if (kind === "ai_review" && /Codex/i.test(label || "")) return "Codex 내부 이벤트/진단 로그 SQLite DB입니다. .codex/sessions의 세션 jsonl은 아니며, Codex 종료 후 VACUUM/수동 검토 대상으로 분리합니다.";
  if (kind === "ai_review") return "AI 도구 내부 로그 DB입니다. 세션 jsonl은 아니지만 앱 동작/진단에 쓰일 수 있어 실행 중 삭제하지 마세요.";
  if (kind === "protected_history" && /Claude/i.test(label || "") && /(sessions$|command history|file history|shell snapshots|session environments)/i.test(label || "")) return "Claude Code 대화/세션 기록입니다. 사용자가 되살려 볼 수 있는 실제 세션 기록이라 자동 정리 대상에서 제외합니다.";
  if (kind === "protected_history" && /Claude/i.test(label || "")) return "Claude 로컬 에이전트/Cowork 작업공간입니다. audit 로그, uploads, outputs가 포함될 수 있어 자동 정리 대상에서 제외합니다.";
  if (kind === "protected_history" && /Codex/i.test(label || "")) return "Codex 대화/session jsonl 기록입니다. 사용자가 되살려 볼 수 있는 실제 세션 기록이라 자동 정리 대상에서 제외합니다.";
  if (kind === "protected_history") return "대화/작업 세션 기록입니다. 공간은 보이지만 자동 정리 대상에서 제외합니다.";
  if (kind === "known_app" && /INNORIX/i.test(label || "")) return "사용자 영역에 설치되는 웹 파일 전송 모듈입니다. 시스템 보호 앱이 아니며 LaunchAgent와 프로세스를 함께 검토해야 합니다.";
  if (kind === "application") return "설치된 앱입니다. 번들 ID로 다시 검증한 앱 본체와 정확히 귀속되는 사용자 데이터만 휴지통 이동 대상으로 제시합니다.";
  return "저장공간 점검 항목입니다.";
}

function storageAction(kind, label) {
  if (kind === "project_residue") return "공식 clean 명령으로 정리";
  if (kind === "cache") return "캐시 정리 후보";
  if (kind === "temp") return "오래된 임시파일 확인";
  if (kind === "trash") return "휴지통 비우기 후보";
  if (kind === "build_cache") return "필요 시 DerivedData 정리";
  if (kind === "archive") return "필요한 아카이브 보존 후 정리";
  if (kind === "simulator_devices") return "필수 Simulator 기기만 유지";
  if (kind === "simulator_cache") return "Xcode/Simulator 종료 후 검토";
  if (kind === "simulator_runtime") return "필요 런타임 보존";
  if (kind === "android_sdk") return "통째 삭제 금지";
  if (kind === "android_component" && /system images|emulator/i.test(label || "")) return "에뮬레이터 사용 여부 확인";
  if (kind === "android_component") return "빌드 요구 버전 확인";
  if (kind === "toolchain") return "프로젝트 버전 의존성 확인";
  if (kind === "chrome_clone") return "Chrome 종료 후 stale clone 확인";
  if (kind === "ai_vm_cache") return "Claude 종료 후 VM bundle 정리";
  if (kind === "ai_cache") return "다음 실행 재다운로드 감안";
  if (kind === "ai_review" && /Codex/i.test(label || "")) return "Codex 종료 후 VACUUM/수동 검토";
  if (kind === "ai_review") return "앱 종료 후 수동 검토";
  if (kind === "protected_history" && /Claude/i.test(label || "")) return "작업공간 보존";
  if (kind === "protected_history") return "세션 기록 보존";
  if (kind === "known_app" && /INNORIX/i.test(label || "")) return "LaunchAgent 포함 승인형 제거";
  if (kind === "application") return "미리보기 후 휴지통 이동";
  return "수동 확인";
}

function classifyStorageRow(kind, label, sizeGB, volumeRisk) {
  // 프로젝트 잔여물: 재생성 가능하지만 gitignore 사각지대라 커질수록 주의를 끈다.
  if (kind === "project_residue") {
    if (sizeGB >= 2 || (volumeRisk !== "safe" && sizeGB >= 1)) return "warning";
    return sizeGB >= 0.5 ? "info" : "safe";
  }
  if (kind === "ai_vm_cache") return sizeGB >= 1 ? "warning" : "safe";
  if (kind === "ai_cache") return sizeGB >= 1 ? "warning" : (sizeGB >= 0.5 ? "info" : "safe");
  if (kind === "cache" && /Playwright|pnpm|npm/i.test(label || "")) {
    return sizeGB >= 1 ? "warning" : (sizeGB >= 0.5 ? "info" : "safe");
  }
  const disposable = ["cache", "temp", "trash", "build_cache", "chrome_clone", "ai_vm_cache", "ai_cache"];
  if (disposable.includes(kind)) {
    if (sizeGB >= 2 || (volumeRisk !== "safe" && sizeGB >= 1)) return "warning";
    return sizeGB >= 0.5 ? "info" : "safe";
  }
  if (kind === "ai_review") return sizeGB >= 1 ? "warning" : "info";
  if (kind === "protected_history") return sizeGB >= 1 ? "info" : "safe";
  if (kind === "known_app") return "warning";
  if (kind === "archive") return sizeGB >= 2 && volumeRisk !== "safe" ? "warning" : "info";
  if (kind === "application") return sizeGB >= 1 ? "info" : "safe";
  if (/^(android_|simulator_|toolchain)/.test(kind)) return sizeGB >= 1 ? "info" : "safe";
  return "info";
}

function parseStoragePaths(text, volumeRisk) {
  return String(text || "").trim().split(/\r?\n/).filter(Boolean).map(line => {
    const parts = line.split("\t");
    if (parts.length < 4) return null;
    const kind = parts[0];
    const label = parts[1];
    const path = parts[2];
    const sizeGB = kind === "application" ? appKbToGb(parts[3]) : kbToGb(parts[3]);
    const measureStatus = parts[4] || "ok";
    const measureNote = parts[5] || "";
    return {
      risk: measureStatus === "timed_out" ? "info" : classifyStorageRow(kind, label, sizeGB, volumeRisk),
      kind,
      label,
      sizeGB,
      path,
      measureStatus,
      cleanupId: parts[6] || "",
      note: measureNote || storageNote(kind, label),
      action: storageAction(kind, label)
    };
  }).filter(Boolean).sort((a, b) => b.sizeGB - a.sizeGB);
}

function parseStorageAccess(text) {
  const rows = String(text || "").trim().split(/\r?\n/).filter(Boolean).map(line => {
    const parts = line.split("\t");
    if (parts.length < 5) return null;
    return {
      risk: parts[3] === "blocked" ? "warning" : "info",
      kind: parts[0],
      label: parts[1],
      path: parts[2],
      status: parts[3],
      note: parts[4]
    };
  }).filter(Boolean);
  return {
    checks: rows,
    issues: rows.filter(row => row.status === "blocked")
  };
}

function parseStorageRuntime(text) {
  return String(text || "").trim().split(/\r?\n/).filter(Boolean).map(line => {
    const parts = line.split("\t");
    if (parts.length < 6) return null;
    return {
      kind: parts[0],
      label: parts[1],
      count: Number(parts[2] || 0),
      risk: parts[3] || "info",
      action: parts[4],
      note: parts[5],
      pid: Number(parts[6] || 0),
      parentPid: Number(parts[7] || 0),
      elapsed: parts[8] || "",
      channel: parts[9] || "",
      state: parts[10] || "",
      profile: parts[11] || "",
      controller: parts[12] || "",
      memoryKB: Number(parts[13] || 0),
      treeMemoryKB: Number(parts[14] || parts[13] || 0),
      treeProcessCount: Number(parts[15] || 0)
    };
  }).filter(Boolean);
}

function browserAutomationStatus(runtimeSignals) {
  const roots = (runtimeSignals || []).filter(signal => signal.kind === "browser_automation_root");
  const systemRoots = roots.filter(signal => signal.channel === "system");
  const isolatedRoots = roots.filter(signal => signal.channel === "isolated");
  const orphanedRoots = roots.filter(signal =>
    signal.state === "orphan_candidate" || signal.state === "orphaned"
  );
  const rootMemoryKB = roots.reduce((total, signal) => total + Number(signal.memoryKB || 0), 0);
  const treeMemoryKB = roots.reduce((total, signal) => total + Number(signal.treeMemoryKB || 0), 0);
  const globalConfigPath = homeDir() + "/.playwright/cli.config.json";
  const globalConfigPresent = pathExists(globalConfigPath);
  const globalConfig = globalConfigPresent ? readJson(globalConfigPath, {}, 256 * 1024) : {};
  const browserConfig = globalConfig && typeof globalConfig.browser === "object"
    ? globalConfig.browser : {};
  const globalIsolationConfigured = browserConfig.browserName === "chromium"
    && browserConfig.isolated === true;
  const isolatedBrowserInstalled = pathExists(homeDir() + "/Library/Caches/ms-playwright")
    || pathExists(homeDir() + "/.cache/ms-playwright");
  const verdict = orphanedRoots.length ? "orphaned" :
    systemRoots.length ? "conflict_possible" :
      isolatedRoots.length ? "isolated_active" : "clear";
  return {
    verdict,
    rootCount: roots.length,
    systemRootCount: systemRoots.length,
    isolatedRootCount: isolatedRoots.length,
    orphanedRootCount: orphanedRoots.length,
    rootMemoryKB,
    treeMemoryKB,
    globalConfigPresent,
    globalIsolationConfigured,
    isolatedBrowserInstalled,
    configLocation: "~/.playwright/cli.config.json",
    note: orphanedRoots.length
      ? "상위 소유 작업을 확인할 수 없는 오래된 브라우저 자동화가 남아 있습니다. 잔류 후보이며 자동 종료하지 않습니다."
      : systemRoots.length
        ? "자동화가 기본 Chrome 채널을 사용해 일반 브라우저 실행과 충돌할 수 있습니다."
        : isolatedRoots.length
          ? "자동화가 격리 브라우저 채널에서 실행 중입니다."
          : "현재 브라우저 자동화 루트가 감지되지 않았습니다."
  };
}

function parseCollectionStatus(text) {
  const sources = String(text || "").trim().split(/\r?\n/).filter(Boolean).map(line => {
    const parts = line.split("\t");
    if (parts.length < 4 || !/^[a-z0-9_]+$/.test(parts[0])) return null;
    const status = ["ok", "permission_denied", "unavailable", "timed_out", "failed"].includes(parts[2])
      ? parts[2] : "failed";
    return {
      id: parts[0],
      label: parts[1] || parts[0],
      status,
      required: parts[3] === "true",
      detail: parts[4] || ""
    };
  }).filter(Boolean);
  if (!sources.length) {
    sources.push({
      id: "collector_protocol",
      label: "검사 범위 기록",
      status: "failed",
      required: true,
      detail: "수집 상태 기록이 없어 결과의 완전성을 확인할 수 없습니다."
    });
  }
  const requiredSources = sources.filter(source => source.required);
  const incompleteRequiredSources = requiredSources.filter(source => source.status !== "ok");
  const issues = sources.filter(source => source.status !== "ok");
  return {
    status: incompleteRequiredSources.length ? "incomplete" : "complete",
    complete: incompleteRequiredSources.length === 0,
    completedCount: sources.filter(source => source.status === "ok").length,
    sourceCount: sources.length,
    completedRequiredCount: requiredSources.filter(source => source.status === "ok").length,
    requiredCount: requiredSources.length,
    issues,
    sources
  };
}

function parseSimulatorDevices(text, keepUUIDs, legacyKeepNames) {
  const keep = new Set((keepUUIDs || []).map(value => String(value).toUpperCase()));
  const legacyKeep = new Set(legacyKeepNames || []);
  return String(text || "").trim().split(/\r?\n/).filter(Boolean).map(line => {
    const parts = line.split("\t");
    if (parts.length < 4 || !/^[0-9A-Fa-f-]{36}$/.test(parts[1])) return null;
    const name = parts[0];
    const state = parts[3];
    const isShutdown = state === "Shutdown";
    const uuid = parts[1].toUpperCase();
    const createdAtEpochValue = Number(parts[6] || 0);
    const createdAtEpoch = Number.isFinite(createdAtEpochValue) && createdAtEpochValue > 0
      ? Math.floor(createdAtEpochValue)
      : 0;
    const isLegacyKept = legacyKeep.has(name);
    const isKept = keep.has(uuid) || isLegacyKept;
    return {
      name,
      uuid,
      path: homeDir() + "/Library/Developer/CoreSimulator/Devices/" + uuid,
      runtime: parts[2],
      state,
      createdAtEpoch,
      sizeGB: Math.round((Number(parts[4] || 0) / 1048576) * 10) / 10,
      measureStatus: parts[5] || "ok",
      risk: !isShutdown || isKept ? "safe" : "info",
      protected: !isShutdown || isKept,
      protectionReason: !isShutdown
        ? `현재 ${state || "알 수 없는"} 상태`
        : (isLegacyKept ? "기존 이름 보존 목록 · UUID 전환 필요" : (isKept ? "사용자 보존 목록" : "")),
      cleanupId: `simulator_delete:${uuid}`
    };
  }).filter(Boolean);
}

const TMP_DIR = env("TMP_DIR", "/tmp");
const OUTPUT = env("PCH_OUTPUT", "scan_result.json");
const RAW_PATH = env("PCH_RAW_PATH", "raw_facts.json");
const WHITELIST_PATH = env("PCH_PINNED_WHITELIST", env("PCH_WHITELIST_PATH", "data/whitelist.json"));
const RULES_DIR = env("PCH_RULES_DIR", "rules");
const CONFIG_PATH = env("PCH_CONFIG_PATH", "data/config.json");
const NO_VT = /^true$/i.test(env("PCH_NO_VT", "false"));
const SIMULATOR_KEEP_PATH = env("PCH_SIMULATOR_KEEP_PATH", homeDir() + "/Library/Application Support/Modore/simulator-keep.txt");
const simulatorKeepEntries = readText(SIMULATOR_KEEP_PATH, 64 * 1024)
  .split(/\r?\n/)
  .map(value => value.trim())
  .filter(Boolean);
const simulatorKeepUUIDs = simulatorKeepEntries
  .map(value => value.toUpperCase())
  .filter(value => /^[0-9A-F]{8}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{12}$/.test(value));
const simulatorLegacyKeepNames = simulatorKeepEntries.filter(value =>
  !/^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}$/.test(value)
);
const config = readJson(CONFIG_PATH, {}, 1024 * 1024);
const vt = vtLookup(config, NO_VT);
if (vt.enabled) console.log("  VirusTotal 조회 활성화");

// Rule-engine-only entry point: skip collection and re-grade a captured
// raw_facts.json (PCH_RAW_PATH) into PCH_OUTPUT. Mirrors rule_engine.ps1's CLI
// and gives the cross-engine parity tests a deterministic seam on macOS.
ObjC.import("stdlib");
if (env("PCH_RULE_ENGINE_ONLY", "") === "1") {
  const rawIn = readJson(RAW_PATH, null, 16 * 1024 * 1024);
  if (!rawIn) { console.log("PCH_RAW_PATH를 읽지 못했습니다."); $.exit(2); }
  const loadIssues = [];
  const rules = loadRules(RULES_DIR, loadIssues);
  const wl = whitelistIndex(loadJsonTracked("whitelist", "whitelist", WHITELIST_PATH, {}, 8 * 1024 * 1024, loadIssues));
  const out = applyRules(rawIn, rules, wl, loadIssues);
  writeRequiredText(OUTPUT, JSON.stringify(out, null, 2));
  $.exit(0);
}

const raw = {
  schemaVersion: "1.0",
  scannedAt: env("PCH_SCANNED_AT", new Date().toISOString()),
  computerName: env("PCH_COMPUTER_NAME", "unknown"),
  userName: env("PCH_USER_NAME", "unknown"),
  osVersion: env("PCH_OS_VERSION", "macOS"),
  platform: "macos",
  scannerVersion: "0.3",
  collection: parseCollectionStatus(tmp("collection_status.tsv")),
  findings: [],
  sections: {}
};

raw.sections.cpu = tmp("ps.txt").trim().split(/\r?\n/).filter(Boolean).map(line => {
  const match = line.trim().match(/^(\d+)\s+(\S+)\s+(\S+)\s+(\S+)\s+(\d+)\s+(.+)$/);
  if (!match) return null;
  const [, pid, user, pcpu, pmem, rss, comm] = match;
  // Keep CPU usage and executable identity from the same ps snapshot. A later
  // PID lookup can accidentally attach a reused PID to an unrelated process.
  const path = comm;
  return { name: basename(path), pid_: Number(pid), cpu: Number(pcpu), memoryMB: Math.round(Number(rss) / 10.24) / 100, path, sig: null, vt: vt.file(path) };
}).filter(Boolean).sort((a,b) => b.cpu - a.cpu);
raw.sections.gpu = [];

// 관측 구간 동안 실제로 CPU를 쓴 프로세스. cpu 섹션의 %cpu가 생애 평균인 것과
// 달리 여기 cpuPercent는 두 시점 사이의 점유율이고, responsible*는 그 일을
// 시작한 조상이다. 인터프리터 이름만 보고 무관한 앱을 범인으로 읽지 않으려면
// 조상을 함께 봐야 한다.
{
  const observed = tmp("idle_cpu.tsv").split(/\r?\n/).filter(Boolean);
  let windowSeconds = 0;
  const rows = [];
  observed.forEach(line => {
    const parts = line.split("\t");
    if (parts[0] === "windowSeconds") {
      windowSeconds = Number(parts[1] || 0);
      return;
    }
    if (parts[0] !== "process" || parts.length < 7) return;
    const pid = Number(parts[2]);
    const responsiblePid = Number(parts[4]);
    if (!Number.isFinite(pid) || !Number.isFinite(responsiblePid)) return;
    rows.push({
      name: parts[3],
      pid_: pid,
      cpuPercent: Number(parts[1]) || 0,
      responsiblePid: responsiblePid,
      responsibleName: parts[5],
      startedFromShell: parts[6] === "true",
      selfResponsible: responsiblePid === pid
    });
  });
  raw.sections.backgroundCpu = rows.map(row =>
    Object.assign({ windowSeconds: windowSeconds }, row)
  );
}

// lsof escapes a space inside a COMMAND name as literal "\x20" ("Codex " ->
// "Codex\x20") -- that escaping is what keeps whitespace field-splitting
// correct, but passed through verbatim it leaks into the UI and into rule
// matching against process names. Confirmed against real output that lsof
// drops a partial escape rather than truncating mid-sequence, so replacing
// the complete "\x20" form is sufficient. A trailing space left by the
// 9-character truncation ("Codex\x20" -> "Codex ") is invisible in the UI
// while still splitting dedup keys, so it is dropped too.
function lsofCommandName(value) {
  // lsof escapes every byte it considers unprintable, not just the space that
  // motivated this: a tab arrives as \x09 and a non-ASCII name as a run of
  // \xNN bytes. Decoding only \x20 left those literal in the reported name
  // and in anything matching on it. A run is decoded as UTF-8 so multi-byte
  // names reassemble instead of turning into per-byte mojibake; control bytes
  // become a space, and an undecodable run degrades to a space rather than
  // throwing mid-scan.
  return String(value || "")
    .replace(/(?:\\x[0-9A-Fa-f]{2})+/g, run => {
      const bytes = run.match(/[0-9A-Fa-f]{2}/g).map(hex => parseInt(hex, 16));
      if (bytes.every(byte => byte < 32 || byte === 127)) return " ";
      try {
        return decodeURIComponent(bytes.map(byte =>
          "%" + (byte < 16 ? "0" : "") + byte.toString(16)
        ).join(""));
      } catch (error) {
        return " ";
      }
    })
    .replace(/ +$/, "");
}

const connections = [];
tmp("net.txt").split(/\r?\n/).forEach(line => {
  if (!line.includes("->") || !line.includes("ESTABLISHED")) return;
  const parts = line.trim().split(/\s+/);
  if (parts.length < 2) return;
  const m = line.match(/->([\d.]+|\[?[0-9a-fA-F:]+\]?):(\d+)/);
  if (!m) return;
  const ip = m[1].replace(/^\[|\]$/g, "");
  if (isLocalIp(ip)) return;
  connections.push({ process: lsofCommandName(parts[0]), pid_: Number(parts[1]), remoteAddress: ip, remotePort: Number(m[2]), path: "", vtIp: null });
});
raw.sections.network = connections
  .filter((c, i, arr) => arr.findIndex(x => x.process === c.process && x.remoteAddress === c.remoteAddress && x.remotePort === c.remotePort) === i);

raw.sections.listeningPorts = tmp("listen.txt").split(/\r?\n/).map(line => {
  if (!line.includes("LISTEN")) return null;
  const parts = line.trim().split(/\s+/);
  const m = line.match(/:(\d+)\s*\(LISTEN\)/);
  if (!m || parts.length < 2) return null;
  const name = lsofCommandName(parts[0]);
  return { port: Number(m[1]), name: name, process: name, pid_: Number(parts[1]), path: "" };
}).filter(Boolean).filter((p, i, arr) => arr.findIndex(x => x.port === p.port) === i).sort((a,b) => a.port - b.port);

// Inventory only, from TCC.db's own access grants -- not live in-use
// detection (macOS gives no entitlement-free way to ask "is another app
// using the camera right now"), and no danger/warning verdict: most grants
// here are ordinary (Zoom, FaceTime, browsers), so guessing which ones are
// "concerning" without a curated allowlist would just be noise.
raw.sections.privacyPermissions = tmp("privacy.tsv").trim().split(/\r?\n/).filter(Boolean).map(line => {
  const parts = line.split("\t");
  if (parts.length < 2) return null;
  const [service, client] = parts;
  const kind = service === "kTCCServiceCamera" ? "camera"
    : service === "kTCCServiceMicrophone" ? "microphone" : null;
  if (!kind || !client) return null;
  return { kind, client };
}).filter(Boolean);

// Read-only version comparison from brew outdated --verbose, run with
// HOMEBREW_NO_AUTO_UPDATE=1 by the collector so it never triggers a network
// tap refresh -- results reflect whatever tap metadata is already on disk.
// Casks compare with "!=" instead of "<" since cask versions aren't always
// strictly ordered; a formula can also list multiple installed versions
// comma-separated inside the parens (e.g. "sqlite (3.53.2, 3.53.3) < 3.53.4").
// A pinned formula or cask appends " [pinned at X]" after the latest version,
// which an end-anchored latest-version capture silently dropped: the row
// vanished from this list while the collector's own line count still included
// it, so the "N개 업데이트" total disagreed with the rows shown, and a pinned
// package's available update was invisible. The suffix is captured instead so
// the row survives and can say why it is being held back.
raw.sections.devtoolUpdates = tmp("devtool_updates.txt").trim().split(/\r?\n/).filter(Boolean).map(line => {
  const m = line.match(/^(\S+)\s+\((.+?)\)\s+(?:<|!=)\s+(\S+)(\s+\[pinned at [^\]]*\])?\s*$/);
  if (!m) return null;
  const [, name, current, latest, pinned] = m;
  return { name, current, latest, pinned: !!pinned };
}).filter(Boolean);

// codesign -dv writes its verdict to stderr, and exits non-zero for a
// genuinely unsigned binary -- doShellScript() would throw and the stderr
// text (which is what actually says "code object is not signed") would be
// lost inside the exception. Force exit 0 and merge stderr in, then recover
// the real exit code from a trailing marker: this was silently hardcoded to
// verified:false/signer:"" (a lie, not an absence of data) since the
// Python->JXA port dropped codesign verification entirely.
function codesignVerify(path) {
  if (!path || !pathExists(path)) return { verified: false, signer: "" };
  // -dv alone (what the pre-port Python reference used) never prints
  // Authority= lines on this macOS version -- confirmed directly, not
  // assumed -- so signer would have been blank even before the JXA port
  // dropped verification entirely. -dvv is required to actually get it.
  const output = run("/usr/bin/codesign -dvv " + escapeShell(path) + " 2>&1; /bin/echo \"___EXIT:$?\"");
  const exitMatch = output.match(/___EXIT:(\d+)\s*$/);
  const exitCode = exitMatch ? Number(exitMatch[1]) : 1;
  const body = exitMatch ? output.slice(0, exitMatch.index) : output;
  const verified = exitCode === 0 && !body.includes("Signature=adhoc") && !body.includes("not signed");
  // doShellScript returns CR (\r) line endings, not LF -- confirmed directly
  // against real output, not assumed. A [^\n]+ regex here would run past the
  // Authority line onto everything after it, since \r isn't excluded.
  const authorityMatch = body.match(/Authority=([^\r\n]+)/);
  const signer = authorityMatch ? authorityMatch[1].trim() : "";
  return { verified, signer };
}
const startup = [], autoruns = [];
tmp("plists.txt").trim().split(/\r?\n/).filter(Boolean).forEach(path => {
  const label = basename(path).replace(/\.plist$/, "");
  const program = run("/usr/libexec/PlistBuddy -c 'Print :Program' " + escapeShell(path) + " 2>/dev/null || /usr/libexec/PlistBuddy -c 'Print :ProgramArguments:0' " + escapeShell(path) + " 2>/dev/null");
  if (!program) return;
  startup.push({ location: path.replace(/\/[^/]+$/, ""), name: label, command: program, launchString: program });
  const sig = codesignVerify(program);
  autoruns.push({ category: path.includes("Daemons") ? "System LaunchDaemon" : "LaunchAgent", entry: label, image: program, signer: sig.signer, verified: sig.verified, launchString: program, sha256: "", vt: null });
});

// launchd_jobs/login_items/kexts/system_extensions were collected (bash
// already records their own collection status) but never fed to the rule
// engine or whitelist -- the dashboard implied they'd been judged when they
// were invisible. None of these commands expose a filesystem path, so
// verified/signer stay honestly false/"" (no fact to assert) rather than
// inventing one; they still go through the same classify()/whitelist
// pipeline as every other autorun so a recognized name (Dropbox, VS Code,
// browsers, ...) reads as safe instead of a blanket "first time seeing
// this" on every ordinary dev machine.
function isNoiseLaunchdLabel(label) {
  if (!label) return true;
  if (/^com\.apple\./i.test(label)) return true;
  // Per-app-launch XPC service registrations (e.g.
  // "application.com.caldis.Mos.26820450.26820456") are not persistence --
  // they exist only while that app happens to be running right now.
  // Confirmed directly against this machine's real launchctl list output;
  // an unfiltered pass surfaced these as false "third-party autorun" noise.
  if (/^application\./i.test(label)) return true;
  if (/\.\d{5,}\.\d{5,}$/.test(label)) return true;
  return false;
}
tmp("launchctl.txt").trim().split(/\r?\n/).slice(1).forEach(line => {
  const label = line.split("\t")[2];
  if (isNoiseLaunchdLabel(label)) return;
  autoruns.push({ category: "Launchd Job", entry: label, image: "", signer: "", verified: false, launchString: label, sha256: "", vt: null });
});
tmp("loginitems.txt").split(",").map(s => s.trim()).filter(Boolean).forEach(name => {
  autoruns.push({ category: "Login Item", entry: name, image: "", signer: "", verified: false, launchString: name, sha256: "", vt: null });
});
tmp("kexts.txt").trim().split(/\r?\n/).forEach(line => {
  // kmutil showloaded --list-only: "idx refs addr size wired name (version) uuid <deps>"
  const m = line.trim().match(/^\d+\s+\d+\s+\S+\s+\S+\s+\S+\s+(\S+)\s+\(/);
  const label = m ? m[1] : null;
  if (isNoiseLaunchdLabel(label)) return;
  autoruns.push({ category: "Kernel Extension", entry: label, image: "", signer: "", verified: false, launchString: label, sha256: "", vt: null });
});
// systemextensionsctl's real column format for a populated list couldn't be
// verified against live output on this machine (0 loaded); this only reads
// the header count and treats any other non-separator line as one entry
// verbatim rather than guessing at a column split it can't confirm.
tmp("sysexts.txt").trim().split(/\r?\n/).forEach(line => {
  const trimmed = line.trim();
  if (!trimmed || /^\d+\s+extension/i.test(trimmed) || /^-+/.test(trimmed)) return;
  autoruns.push({ category: "System Extension", entry: trimmed, image: "", signer: "", verified: false, launchString: trimmed, sha256: "", vt: null });
});

raw.sections.startup = startup;
raw.sections.autoruns = autoruns;
raw.sections.scheduledTasks = [];

const sec = {};
tmp("security.txt").split(/\r?\n/).forEach(line => {
  const idx = line.indexOf("=");
  if (idx > 0) sec[line.slice(0, idx).trim()] = line.slice(idx + 1).trim();
});
raw.sections.macosSecurity = { gatekeeper: String(sec.GATEKEEPER || "").toLowerCase(), sip: String(sec.SIP || "").toLowerCase(), xprotectVersion: sec.XPROTECT_VERSION || "" };
raw.sections.defender = {};
raw.sections.recentInstalls = run("find /Applications -maxdepth 1 -name '*.app' -mtime -30 -print 2>/dev/null").split(/\r?\n/).filter(Boolean).map(p => ({
  installDate: run("stat -f '%Sm' -t '%Y-%m-%d' " + escapeShell(p)),
  name: basename(p).replace(/\.app$/, ""),
  publisher: run("/usr/libexec/PlistBuddy -c 'Print :CFBundleIdentifier' " + escapeShell(p + "/Contents/Info.plist") + " 2>/dev/null")
}));
const load = {};
tmp("load.txt").split(/\r?\n/).forEach(line => {
  const idx = line.indexOf("=");
  if (idx > 0) load[line.slice(0, idx).trim()] = line.slice(idx + 1).trim();
});
function measuredNumber(value) {
  return value !== undefined && String(value).trim() !== "" && Number.isFinite(Number(value)) ? Number(value) : null;
}
raw.sections.systemLoad = {
  cpuPercent: measuredNumber(load.CPU_PCT),
  cpuMeasurement: "systemIntervalPercent",
  memoryPercent: measuredNumber(load.MEM_PCT),
  memoryMeasurement: "activeAndWiredPercent",
  memoryPressure: [1, 2, 4].includes(measuredNumber(load.MEM_PRESSURE)) ? Number(load.MEM_PRESSURE) : null,
  totalMemoryGB: measuredNumber(load.MEM_TOTAL_GB)
};
const storageVolume = parseStorageDf(tmp("storage_df.txt"));
const storageItems = parseStoragePaths(tmp("storage_paths.tsv"), storageVolume.risk);
const storageAccess = parseStorageAccess(tmp("storage_access.tsv"));
const storageRuntime = parseStorageRuntime(tmp("storage_runtime.tsv"));
const browserAutomation = browserAutomationStatus(storageRuntime);
const simulatorDevices = parseSimulatorDevices(
  tmp("storage_simulators.tsv"),
  simulatorKeepUUIDs,
  simulatorLegacyKeepNames
);
const cleanupKinds = ["cache", "temp", "trash", "build_cache", "chrome_clone", "ai_vm_cache", "ai_cache", "known_app"];
const cleanupCandidates = storageItems.filter(item =>
  cleanupKinds.includes(item.kind) && !!item.cleanupId &&
    (item.risk === "warning" || item.measureStatus === "timed_out")
);
// Keep the established cleanupCandidates contract limited to global/fixed recipes.
// Exact dynamic paths are a separate recovery surface: cleanup.sh accepts them
// only through a bounded pinned-FD request and independently revalidates each
// kind's path, ownership, and liveness evidence.
const dynamicRecoveryKinds = ["project_residue", "transient_workspace"];
const dynamicRecoveryCandidates = storageItems.filter(item =>
  dynamicRecoveryKinds.includes(item.kind) && item.cleanupId === item.kind
);
const recoveryCleanupCandidates = storageItems.filter(item =>
  cleanupKinds.includes(item.kind) && !!item.cleanupId
);
const recoveryCandidates = recoveryCleanupCandidates.concat(dynamicRecoveryCandidates)
  .filter((item, index, rows) => rows.findIndex(candidate => candidate.path === item.path) === index);
const reviewKinds = ["ai_review", "protected_history"];
// ai_cache items never carry a cleanupId (no delete recipe exists for them yet), so
// cleanupCandidates always excludes them regardless of risk. Without this bucket they
// were silently absent from every list the app renders — e.g. an 11GB Ollama model
// cache would be measured but never shown. developerToolchains also carries the
// owner-review inventory (project_residue is additionally copied into the
// separately approved recovery surface), which is exactly ai_cache's contract.
const developerKinds = ["android_sdk", "android_component", "simulator_devices", "simulator_cache", "simulator_runtime", "toolchain", "archive", "project_residue", "ai_cache"];
const simulatorDeveloperItems = storageItems
  .filter(item => /^simulator_/.test(item.kind))
  .slice(0, 6);
const otherDeveloperItems = storageItems
  .filter(item => developerKinds.includes(item.kind) && !/^simulator_/.test(item.kind))
  .slice(0, 20);
raw.sections.storage = {
  volume: storageVolume,
  cleanupCandidates: cleanupCandidates.slice(0, 20),
  recoveryCandidates: recoveryCandidates.slice(0, 40),
  reviewCandidates: storageItems.filter(item => reviewKinds.includes(item.kind)),
  developerToolchains: simulatorDeveloperItems.concat(otherDeveloperItems),
  applications: storageItems.filter(item => item.kind === "application").slice(0, 20),
  largestItems: storageItems.slice(0, 30),
  accessChecks: storageAccess.checks,
  accessIssues: storageAccess.issues,
  runtimeSignals: storageRuntime,
  browserAutomation,
  simulatorDevices
};
const bootedSimulators = storageRuntime.filter(item => item.kind === "booted_simulator");
const warningRuntimeSignals = storageRuntime.filter(item => item.kind !== "booted_simulator" && item.risk === "warning");
const claudeVm = storageItems.find(item => item.kind === "ai_vm_cache" && Number(item.sizeGB || 0) >= 5);
const codexLogDb = storageItems.find(item => item.kind === "ai_review" && /Codex/i.test(item.label || "") && Number(item.sizeGB || 0) >= 1);
if (claudeVm) {
  raw.findings.push({
    level: "warning",
    category: "storage",
    actionTarget: "cleanup",
    title: "Claude VM bundle 정리 후보",
    detail: `${claudeVm.sizeGB}GB 규모의 Claude Cowork/로컬 에이전트 VM 이미지가 있습니다. 세션 기록과 분리된 재생성 가능 런타임이지만 Claude를 완전히 종료한 뒤 지우세요.`
  });
}
if (codexLogDb) {
  raw.findings.push({
    level: "warning",
    category: "storage",
    actionTarget: "cleanup",
    title: "Codex 로그 DB 수동 검토",
    detail: `${codexLogDb.sizeGB}GB 규모의 Codex 내부 이벤트 로그 DB가 있습니다. 세션 jsonl은 아니며, Codex 실행 중 삭제하지 말고 필요하면 앱 종료 후 VACUUM/수동 검토로 줄이세요.`
  });
}
if (bootedSimulators.length >= 2) {
  raw.findings.push({
    level: "warning",
    category: "storage",
    actionTarget: "development",
    title: "Simulator 여러 대가 Booted 상태",
    detail: `${bootedSimulators.map(item => item.label).join(", ")}가 동시에 켜져 있습니다. Bitxel/TrashMonster 작업 대상에 맞춰 한 대만 켜두면 CoreSimulator 프로세스와 캐시 재생성을 줄일 수 있습니다.`
  });
}
if (warningRuntimeSignals.length) {
  raw.findings.push({
    level: "warning",
    category: "storage",
    actionTarget: "development",
    title: "반복 생성원 정리 필요",
    detail: warningRuntimeSignals.map(item => `${item.label} ${item.count}개`).join(", ") + "가 감지되었습니다. 공간을 지워도 이 실행원이 남아 있으면 캐시와 임시 clone이 다시 생길 수 있습니다."
  });
}
if (storageAccess.issues.length) {
  raw.findings.push({
    level: "warning",
    category: "storage",
    actionTarget: "privacy",
    title: "Full Disk Access 확인 필요",
    detail: `macOS 개인정보 보호 설정 때문에 ${storageAccess.issues.length}개 영역을 읽지 못했을 수 있습니다. 리포트가 비어 보이면 시스템 설정 > 개인정보 보호 및 보안 > 전체 디스크 접근 권한에서 앱 또는 Terminal 권한을 확인하세요.`
  });
}
if (storageVolume.risk === "danger" || storageVolume.risk === "warning") {
  raw.findings.push({
    level: storageVolume.risk,
    category: "storage",
    actionTarget: "cleanup",
    title: "macOS 저장공간 막대 해석 필요",
    detail: `남은 공간 ${storageVolume.freeGB}GB, 사용률 ${storageVolume.usePercent}%입니다. macOS가 System Data/Developer로 뭉뚱그린 항목을 삭제 전 실제 경로와 성격으로 구분하세요.`
  });
  const cleanupGB = uniqueStorageTotal(cleanupCandidates);
  if (cleanupGB >= 2) {
    raw.findings.push({
      level: "warning",
      category: "storage",
      actionTarget: "cleanup",
      title: "캐시/임시파일 정리 후보",
      detail: `재생성 가능한 캐시·임시파일 후보가 약 ${cleanupGB}GB입니다. Developer 항목의 SDK/시뮬레이터/언어 도구체인은 통째 삭제하지 말고 버전 요구사항을 확인하세요.`
    });
  }
}
raw.sections.virustotal = { enabled: vt.enabled, callsThisScan: vt.calls, cacheHours: vt.enabled ? vt.cacheHours : 0, skippedForBudget: vt.skippedForBudget };
raw.sections.sysinternals = { sigcheckEnabled: false, autorunscEnabled: false, note: "macOS는 codesign + launchctl 사용" };

vt.save();
writeRequiredText(RAW_PATH, JSON.stringify(raw, null, 2));
const loadIssues = [];
const rules = loadRules(RULES_DIR, loadIssues);
const wl = whitelistIndex(loadJsonTracked("whitelist", "whitelist", WHITELIST_PATH, {}, 8 * 1024 * 1024, loadIssues));
const result = applyRules(raw, rules, wl, loadIssues);
writeRequiredText(OUTPUT, JSON.stringify(result, null, 2));
console.log(`  - 위험: ${result.summary.dangerCount} 건`);
console.log(`  - 확인: ${result.summary.warningCount} 건`);
if (!result.summary.collectionComplete) console.log("  - 검사 범위: 불완전");
if (vt.enabled) console.log(`  - VT 조회: ${vt.calls} 건`);
