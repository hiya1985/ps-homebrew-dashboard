// Extra dashboard features. Uses $, api, TARGET, CFG from index.html.
"use strict";
const H = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
// a string as a JS literal, safe inside an on*="..." attribute
const A = s => H(JSON.stringify(String(s ?? "")));
const SZ = n => n >= 1073741824 ? (n/1073741824).toFixed(2)+" GB" : n >= 1048576 ? (n/1048576).toFixed(1)+" MB" : n >= 1024 ? (n/1024).toFixed(1)+" KB" : (n||0)+" B";
const postJSON = (url, body) => api(url, {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(body||{})});
const when = t => { const d = new Date(t); return isNaN(d) ? t : d.toLocaleString(); };

// Read an NDJSON stream, calling onMsg for each object. Returns false if aborted.
async function streamJSON(url, opts, onMsg){
  const res = await fetch(url, opts);
  const ct = res.headers.get("content-type") || "";
  if(!ct.includes("ndjson")){ const j = await res.json().catch(()=>({error:res.statusText})); onMsg({done:{ok:!!j.ok, ...j}}); return true; }
  const rd = res.body.getReader(), dec = new TextDecoder(); let buf = "";
  for(;;){
    const {value, done} = await rd.read(); if(done) break;
    buf += dec.decode(value, {stream:true}); let i;
    while((i = buf.indexOf("\n")) >= 0){ const ln = buf.slice(0, i); buf = buf.slice(i+1); if(ln) onMsg(JSON.parse(ln)); }
  }
  return true;
}

// ============================================================ GAMES & SAVES
let GAMES = [], SAVES_GAME = null;
// which console (PS4/PS5 + address) the page is looking at: per-console lists remember it
const consoleKey = () => TARGET + "@" + (((typeof CFG !== "undefined" && CFG) ? CFG[TARGET] : null) || {}).ip;
async function gamesIfEmpty(){       // other views need titles; drop a reply from a console we left
  if(GAMES.length) return;
  const where = consoleKey(), g = await api("/api/games?target="+TARGET);
  if(g.ok && where === consoleKey()) GAMES = g.games;
}
window.view_games = () => { if(!GAMES.length) loadGames().then(loadAutoBackup); else { if(!$("gamesGrid").querySelector(".game")) renderGames(); loadAutoBackup(); }
  loadAllBackups(); };
async function fetchGamesQuiet(){   // used by other views; keeps the Games summary in sync
  const where = consoleKey(), g = await api("/api/games?target="+TARGET);
  if(g.ok && where === consoleKey()){ GAMES = g.games; $("gamesSummary").textContent = "· "+GAMES.length+" installed · "+SZ(g.total); }
}
async function loadGames(){
  $("gamesGrid").innerHTML = "<div class='muted'>reading /user/app from the console…</div>";
  const where = consoleKey(), r = await api("/api/games?target="+TARGET);
  if(where !== consoleKey()) return;               // switched console meanwhile: its own load is coming
  if(!r.ok){ $("gamesGrid").innerHTML = "<div class='log'>error: "+H(r.error)+"</div>"; return; }
  GAMES = r.games;
  $("gamesSummary").textContent = "· "+GAMES.length+" installed · "+SZ(r.total);
  renderGames();
}
function renderGames(){
  const q = $("gamesFilter").value.trim().toLowerCase();
  const list = GAMES.filter(g => !q || (g.title+" "+g.id).toLowerCase().includes(q));
  $("gamesGrid").innerHTML = list.map(g => `
    <div class="game">
      <img src="/api/games/icon?id=${H(g.id)}&target=${TARGET}" alt="" loading="lazy" onerror="this.outerHTML='<div class=noicon></div>'">
      <div style="min-width:0">
        <div class="t">${H(g.title || g.id)}</div>
        <div class="m">${H(g.id)} · ${H(g.kind || "?")} · v${H(g.version || "?")}${g.patch_version ? " → update "+H(g.patch_version) : ""}</div>
        <div class="m">${SZ(g.size + g.patch_size)}${g.patch_size ? " (update "+SZ(g.patch_size)+")" : ""}${g.fw ? " · fw "+H(g.fw) : ""}</div>
        ${updBadge(g)}
        <div class="b">
          <button class="ghost" onclick="openSaves(${A(g.id)})">Saves${g.saves.length ? "" : " (none)"}</button>
          <button class="ghost" onclick="openFolder(${A('/user/app/'+g.id)})">Files</button>
          ${g.saves.length ? `<button class="ghost" onclick="openFolder(${A('/user/home/'+g.saves[0]+'/savedata/'+g.id)})">Save folder</button>` : ""}
          ${TARGET === "ps4" && g.patch_version ? `<button class="ghost danger" onclick="uninstallGame(${A(g.id)},'patch')" title="remove only the installed update">Remove update</button>` : ""}
          ${TARGET === "ps4" ? `<button class="ghost danger" onclick="uninstallGame(${A(g.id)},'game')">Uninstall</button>` : ""}
        </div>
      </div>
    </div>`).join("") || "<div class='muted'>no matches</div>";
}
function openFolder(p){ document.querySelector('nav button[data-view=files]').click(); listDir(p); }
// ---- game updates (Sony's public update server) and uninstall (Remote Package Installer)
let UPDATES = {};
function updBadge(g){
  const u = UPDATES[g.id]; if(!u) return "";
  if(u.error) return `<div class="m"><span class="badge" title="${H(u.error)}">update check failed</span></div>`;
  if(!u.latest) return `<div class="m"><span class="badge">no updates published</span></div>`;
  if(!u.newer) return `<div class="m"><span class="badge ok">up to date (${H(u.latest)})</span></div>`;
  return `<div class="m"><span class="badge ${u.needs_fw ? "bad" : "warn"}" title="${u.needs_fw ? "this update needs firmware " + H(u.fw) + ", newer than your console's" : "download it from a source you trust and install it from Packages"}">update ${H(u.latest)} available · ${SZ(u.size)}${u.fw ? " · needs fw " + H(u.fw) : ""}</span></div>`;
}
async function checkGameUpdates(btn){
  if(TARGET !== "ps4"){ $("gamesSummary").textContent = "· the update check is for PS4 games"; return; }
  if(!GAMES.length) await loadGames();
  const games = GAMES.filter(g => /^CUSA\d{5}$/.test(g.id)).map(g => ({id:g.id, version:g.patch_version || g.version}));
  if(!games.length){ $("gamesSummary").textContent = "· no PS4 games to check"; return; }
  btn.disabled = true; btn.textContent = "Checking…";
  const where = consoleKey();
  try{
    const r = await postJSON("/api/games/updates", {games, target:TARGET});
    if(where !== consoleKey()) return;             // results for a console we switched away from
    if(!r.ok){ alert("error: " + r.error); return; }
    UPDATES = {...UPDATES, ...r.results}; renderGames();
    const n = Object.values(r.results).filter(u => u.newer).length;
    $("gamesSummary").textContent = `· ${n} update${n == 1 ? "" : "s"} available (checked ${games.length} games)`;
  }finally{ btn.disabled = false; btn.textContent = "Check for updates"; }
}
async function uninstallGame(id, what){
  const name = gameTitle(id);
  const msg = what === "patch" ? `Remove the update of ${name}? The game stays installed at its base version.`
                               : `Uninstall ${name} (${id}) from the PS4?\n\nYour save data stays on the console; back it up first if you want a copy on this PC.`;
  if(!confirm(msg)) return;
  const r = await postJSON("/api/games/uninstall", {id, what, target:TARGET});
  if(!r.ok){ alert(r.error); return; }
  alert(what === "patch" ? `The update of ${name} was removed.` : `${name} was uninstalled.`);
  GAMES = []; loadGames(true);
}
async function openSaves(id){
  const g = GAMES.find(x => x.id === id) || {id, title:id};
  SAVES_GAME = g;
  $("savesCard").classList.remove("hidden");
  $("savesTitle").textContent = (g.title || id)+" ("+id+")";
  $("savesUsers").innerHTML = "<tr><td colspan=4>loading…</td></tr>"; $("savesBackups").innerHTML = ""; $("savesLog").textContent = "";
  $("savesCard").scrollIntoView({behavior:"smooth", block:"start"});
  const where = consoleKey(), r = await api("/api/saves?id="+encodeURIComponent(id)+"&target="+TARGET);
  if(SAVES_GAME !== g || where !== consoleKey()) return;     // another game or console was picked meanwhile
  if(!r.ok){ $("savesUsers").innerHTML = "<tr><td colspan=4>error: "+H(r.error)+"</td></tr>"; return; }
  $("savesUsers").innerHTML = r.users.map(u => `<tr><td>${H(u.user)} <span class="muted">${H(u.uid)}</span></td>
      <td>${u.saves.map(H).join(", ") || "<span class=muted>none</span>"}</td><td>${SZ(u.size)}</td>
      <td><button class="act mini" onclick="backupSaves(${A(u.uid)})">Back up now</button></td></tr>`).join("")
    || "<tr><td colspan=4 class='muted'>no saves for this game on the console</td></tr>";
  renderBackups($("savesBackups"), r.backups, false);
}
function renderBackups(tb, list, withGame){
  tb.innerHTML = list.map(b => `<tr><td>${H(when(b.created))}${b.auto ? " <span class='badge'>auto</span>" : ""}</td>
      ${withGame ? `<td>${H(b.title || b.id)} <span class="muted">${H(b.id)}</span></td>` : ""}
      <td>${H(b.user)}</td>${withGame ? "" : `<td>${b.files}</td>`}<td>${SZ(b.size)}</td><td>${H(b.note)}</td>
      <td style="white-space:nowrap"><button class="ghost mini" data-f="${H(b.file)}" onclick="restoreBackup(this.dataset.f)">Restore</button>
      <a class="ghost mini" style="text-decoration:none;color:var(--txt);border:1px solid var(--line);background:var(--hover)" href="/api/saves/download?file=${encodeURIComponent(b.file)}">↓</a>
      <button class="ghost danger mini" data-f="${H(b.file)}" onclick="deleteBackup(this.dataset.f)">✕</button></td></tr>`).join("")
    || `<tr><td colspan=${withGame?6:6} class="muted">no backups yet</td></tr>`;
}
async function loadAllBackups(){
  const r = await api("/api/saves/backups");
  if(r.ok) renderBackups($("allBackups"), r.backups, true);
}
async function backupSaves(uid){
  const g = SAVES_GAME; if(!g) return;
  const note = prompt("Optional note for this backup (e.g. 'before boss'):", "") ?? null;
  if(note === null) return;
  $("savesLog").textContent = "backing up…";
  const r = await postJSON("/api/saves/backup", {id:g.id, uid, title:g.title, note, target:TARGET});
  $("savesLog").textContent = r.ok ? `saved ${r.files} files (${SZ(r.size)}) to data\\backups\\${r.file.replaceAll("/","\\")}` : "error: "+r.error;
  if(r.ok){ openSaves(g.id); loadAllBackups(); }
}
async function backupAllSaves(btn){
  if(!confirm(`Back up the saves of every game and user on the ${TARGET.toUpperCase()}? This can take a few minutes.`)) return;
  btn.disabled = true; const log = $("bkAllLog"); log.textContent = "finding saves…";
  try{
    let total = 0, end = null;
    await streamJSON("/api/saves/backup-all", {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify({target:TARGET})}, m => {
      if(m.done && typeof m.done === "object"){ log.textContent = "error: " + (m.done.error || "failed"); return; }   // not a stream: an error reply
      if(m.total != null){ total = m.total; log.textContent = `0 of ${total} games…`; }
      if(m.done != null) log.textContent = `${m.done} of ${total}: ${m.id} (${m.user})${m.error ? " failed: " + m.error : ""}`;
      if(m.finished) end = m;
      if(m.error && m.fatal) log.textContent = "error: " + m.error;
    });
    if(end){
      log.innerHTML = `backed up ${end.count} game save${end.count == 1 ? "" : "s"}` + (end.failed.length ? `, <b>${end.failed.length} failed</b> (${H(end.failed.join(", "))})` : "") +
        (end.bundle ? ` · <a href="/api/saves/download?file=${encodeURIComponent(end.bundle)}">download all as one zip</a>` : "");
    }
    loadAllBackups();
  }finally{ btn.disabled = false; }
}
async function restoreBackup(file){
  if(!confirm("Restore this backup to the console?\n\n"+file+"\n\nThis replaces the game's saves for this user: save files that aren't in the backup are removed.\nClose the game first. Your current saves are backed up automatically before anything changes.")) return;
  const log = $("savesCard").classList.contains("hidden") ? null : $("savesLog");
  if(log) log.textContent = "restoring…";
  const r = await postJSON("/api/saves/restore", {file, target:TARGET});
  const msg = r.ok ? `restored ${r.written} files`+(r.removed ? `, removed ${r.removed} not in the backup.` : ".")+(r.safety_backup ? " Previous saves kept as "+r.safety_backup : "") : "error: "+r.error;
  if(log) log.textContent = msg; else alert(msg);
  loadAllBackups(); if(SAVES_GAME) openSaves(SAVES_GAME.id);
}
async function deleteBackup(file){
  if(!confirm("Delete this backup from the PC? This can't be undone.\n\n"+file)) return;
  const r = await postJSON("/api/saves/delete", {file});
  if(!r.ok) alert("error: "+r.error);
  loadAllBackups(); if(SAVES_GAME && !$("savesCard").classList.contains("hidden")) openSaves(SAVES_GAME.id);
}

// ============================================================ PACKAGES
let PKGS = [], PKG_CTRL = null;
window.view_packages = () => { loadPkgs(); loadRemotePkgs(); rpiCheck(); };
async function loadPkgs(){
  $("pkgRows").innerHTML = "<tr><td colspan=7>reading package headers…</td></tr>";
  const where = consoleKey();
  if(!GAMES.length) await fetchGamesQuiet();
  const inst = GAMES.map(g => g.id+":"+(g.patch_version || g.version)).join(",");
  const r = await api("/api/pkg/local?installed="+encodeURIComponent(inst));
  if(where !== consoleKey()) return;               // "installed" marks were for a console we left
  if(!r.ok){ $("pkgRows").innerHTML = "<tr><td colspan=7>error: "+H(r.error)+"</td></tr>"; return; }
  PKGS = r.packages;
  $("pkgSummary").textContent = r.dirs.length ? "· "+PKGS.length+" in "+r.dirs.join(", ")+(r.firmware ? " · console fw "+r.firmware : " · set your firmware in Settings") : "";
  if(!r.dirs.length){ $("pkgRows").innerHTML = "<tr><td colspan=7>Add your package folders in Settings (e.g. D:\\PS4 Packages).</td></tr>"; return; }
  renderPkgs();
}
function fwBadge(p){
  if(!p.fw) return "<span class='muted'>–</span>";
  const st = p.fw_check?.status;
  return `<span class="badge ${st==="ok"?"ok":st==="bad"?"bad":""}" title="${H(p.fw_check?.text||"")}">${H(p.fw)}</span>`;
}
function renderPkgs(){
  const q = $("pkgFilter").value.trim().toLowerCase(), k = $("pkgKind").value;
  const list = PKGS.filter(p => (!k || p.kind === k) && (!q || (p.name+" "+(p.title||"")+" "+(p.title_id||"")).toLowerCase().includes(q)));
  $("pkgRows").innerHTML = list.map(p => {
    const inst = p.installed_version ? `<span class="badge ok" title="installed on the console">installed ${H(p.installed_version)}</span>` : "";
    return `<tr><td><div>${H(p.title || "(unknown)")}</div><div class="muted mono" style="font-size:11px">${H(p.name)}</div>${p.error ? "<span class='badge bad'>"+H(p.error)+"</span>" : ""}</td>
      <td class="mono">${H(p.title_id||"")}</td><td>${H(p.kind||"")}</td><td>${H(p.app_ver||p.version||"")} ${inst}</td>
      <td>${fwBadge(p)}</td><td>${SZ(p.size)}</td>
      <td style="white-space:nowrap"><button class="act mini" data-p="${H(p.path)}" onclick="uploadPkg(this.dataset.p)">Upload</button>${RPI_OK ? ` <button class="ghost mini" data-p="${H(p.path)}" onclick="rpiInstall(this.dataset.p)" title="the PS4 downloads it from this PC and installs it (Remote Package Installer)">Install on PS4</button>` : ""}</td></tr>`;
  }).join("") || "<tr><td colspan=7 class='muted'>no packages match</td></tr>";
}
async function inspectPkgPath(){
  const path = $("pkgPath").value.trim(); if(!path) return;
  const r = await postJSON("/api/pkg/inspect", {path});
  const log = $("pkgLog"); log.classList.remove("hidden");
  if(!r.ok){ log.textContent = "error: "+r.error; return; }
  const p = r.package;
  log.textContent = `${p.title||"(no title)"} · ${p.title_id} · ${p.kind||p.category} · v${p.app_ver||p.version||"?"} · ${SZ(p.size)}\ncontent id ${p.content_id}`
    + (p.fw ? `\nfirmware: ${p.fw_check?.text||p.fw}` : "");
}
async function uploadPkg(path){
  path = (path||"").trim(); if(!path){ $("pkgPath").focus(); return; }
  if(PKG_CTRL){ alert("An upload is already running."); return; }
  const p = PKGS.find(x => x.path === path);
  if(p?.fw_check?.status === "bad" && !confirm(p.fw_check.text+"\n\nUpload anyway?")) return;
  const ctrl = new AbortController(); PKG_CTRL = ctrl;
  const box = $("pkgUpload"); box.classList.remove("hidden");
  $("pkgUpName").textContent = "Uploading "+path.split(/[\\/]/).pop()+" → /data/pkg";
  $("pkgUpBar").style.width = "0%"; $("pkgUpInfo").textContent = "connecting…";
  try{
    await streamJSON("/api/pkg/upload", {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify({path, target:TARGET}), signal:ctrl.signal}, m => {
      if(m.progress){ const pr = m.progress, pct = pr.sent/pr.total*100, eta = (pr.total-pr.sent)/Math.max(pr.speed,1);
        $("pkgUpBar").style.width = pct.toFixed(1)+"%";
        $("pkgUpInfo").textContent = `${SZ(pr.sent)} of ${SZ(pr.total)} · ${(pr.speed/1048576).toFixed(1)} MB/s · ${eta>90?Math.round(eta/60)+" min":Math.round(eta)+" s"} left`; }
      else if(m.done){ const d = m.done;
        if(d.skipped){ $("pkgUpBar").style.width = "100%"; $("pkgUpInfo").textContent = "already on the console (same size), nothing to do. Install it from GoldHEN → Package Installer."; }
        else if(d.ok){ $("pkgUpBar").style.width = "100%"; $("pkgUpInfo").textContent = `done: ${SZ(d.sent)} in ${d.secs}s, size verified. Now on the PS4: GoldHEN → Package Installer → ${d.dest.split("/").pop()}`; }
        else $("pkgUpInfo").textContent = "error: "+(d.error || (d.remote_size!=null ? `size mismatch (console has ${d.remote_size} of ${d.total} bytes)` : "upload failed")); }
    });
  }catch(e){
    $("pkgUpInfo").textContent = e.name === "AbortError" ? "cancelled, partial file removed" : "error: "+e;
  }finally{ PKG_CTRL = null; loadRemotePkgs(); }
}
function cancelPkgUpload(){
  if(RPI_TASK != null){ postJSON("/api/rpi/cancel", {task_id:RPI_TASK}); RPI_TASK = null; clearTimeout(RPI_TIMER); $("pkgUpInfo").textContent = "cancelled"; return; }
  if(PKG_CTRL) PKG_CTRL.abort(); else $("pkgUpload").classList.add("hidden"); }
// ---- remote install (Remote Package Installer on the PS4)
let RPI_OK = false, RPI_TASK = null, RPI_TIMER = null;
async function rpiCheck(){
  const r = await api("/api/rpi/status"); RPI_OK = !!(r.ok && r.available);
  $("rpiState").innerHTML = RPI_OK ? "<span class='badge ok'>Remote Package Installer found</span> Install on PS4 sends a package straight to the console."
    : "To install straight from this PC, start <b>Remote Package Installer</b> on the PS4 (it's on the Tools page), then reopen this page.";
  if(PKGS.length) renderPkgs();
}
async function rpiInstall(path){
  if(PKG_CTRL || RPI_TASK != null){ alert("An upload or install is already running."); return; }
  const p = PKGS.find(x => x.path === path);
  if(p?.fw_check?.status === "bad" && !confirm(p.fw_check.text+"\n\nInstall anyway?")) return;
  $("pkgUpload").classList.remove("hidden");
  $("pkgUpName").textContent = "Installing "+path.split(/[\\/]/).pop()+" on the PS4"; $("pkgUpBar").style.width = "0%";
  $("pkgUpInfo").textContent = "asking the console to download it… (if Windows Firewall asks, allow it on private networks)";
  const r = await postJSON("/api/rpi/install", {path});
  if(!r.ok){ $("pkgUpInfo").textContent = "error: "+r.error; return; }
  RPI_TASK = r.task_id; rpiPoll();
}
async function rpiPoll(){
  if(RPI_TASK == null) return;
  const r = await api("/api/rpi/progress?task_id="+RPI_TASK);
  if(RPI_TASK == null) return;
  if(!r.ok && r.retry){ RPI_TIMER = setTimeout(rpiPoll, 3000); return; }   // the console is busy: ask again
  if(!r.ok){ $("pkgUpInfo").textContent = "error: "+r.error; RPI_TASK = null; return; }
  $("pkgUpBar").style.width = (r.total ? r.done/r.total*100 : r.preparing).toFixed(1)+"%";
  if(r.error){ $("pkgUpInfo").textContent = "the console reported error "+r.error; RPI_TASK = null; return; }
  if(r.finished){ $("pkgUpBar").style.width = "100%"; $("pkgUpInfo").textContent = "installed: it's on the PS4 home screen"; RPI_TASK = null; GAMES = []; return; }
  $("pkgUpInfo").textContent = r.total ? `${SZ(r.done)} of ${SZ(r.total)}` + (r.rest_sec ? ` · about ${r.rest_sec > 90 ? Math.round(r.rest_sec/60)+" min" : r.rest_sec+" s"} left` : "")
    : `preparing… ${r.preparing}%`;
  RPI_TIMER = setTimeout(rpiPoll, 2000);
}
async function loadRemotePkgs(){
  const where = consoleKey(), r = await api("/api/pkg/remote?target="+TARGET);
  if(where !== consoleKey()) return;               // switched console meanwhile: its own list is coming
  $("pkgRemote").innerHTML = !r.ok ? "<tr><td colspan=3>error: "+H(r.error)+"</td></tr>" :
    (r.files.map(f => `<tr><td class="mono">${H(f.name)}</td><td>${SZ(f.size)}</td>
      <td><button class="ghost danger mini" data-p="/data/pkg/${H(f.name)}" onclick="deleteRemotePkg(this.dataset.p)">Delete</button></td></tr>`).join("")
     || "<tr><td colspan=3 class='muted'>empty</td></tr>");
}
async function deleteRemotePkg(p){
  if(!confirm("Delete "+p+" from the console?\n(Installed games are not affected; this only removes the installer file.)")) return;
  const r = await postJSON("/api/ftp/op", {target:TARGET, op:"delete", path:p});
  if(!r.ok) alert("error: "+r.error);
  loadRemotePkgs();
}

// ============================================================ PAYLOAD FAVOURITES
window.view_payload = () => { $("payloadPort").value = CFG[TARGET].payload_port; loadFavs(); };
async function loadFavs(){
  const r = await api("/api/payloads"); if(!r.ok) return;
  $("favRows").innerHTML = r.items.map(f => `<tr><td>${H(f.name)}</td><td>${SZ(f.size)}</td>
      <td><input type="checkbox" ${f.auto?"checked":""} onchange="updFav('${f.id}',{auto:this.checked})"></td>
      <td><input type="text" value="${f.skip_port||""}" placeholder="–" style="min-width:60px;width:70px" onchange="updFav('${f.id}',{skip_port:this.value})"></td>
      <td style="white-space:nowrap"><button class="act mini" onclick="sendFav('${f.id}',this)">Send</button>
      <button class="ghost danger mini" onclick="delFav('${f.id}')">✕</button></td></tr>`).join("")
    || "<tr><td colspan=5 class='muted'>no favourites yet. Pick a file above and press ☆ Save to favourites, or add a path.</td></tr>";
  showWatch(r.watch);
}
function showWatch(w){
  $("watchToggle").checked = !!w.enabled;
  $("watchState").textContent = !w.enabled ? "off" :
    (w.console_up==null ? "starting…" : w.console_up ? "PS4 online" : "PS4 offline") + (w.busy ? " · sending…" : "") + (w.last ? " · last: "+w.last : "");
}
async function setWatch(on){ const r = await postJSON("/api/payloads/watch", {enabled:on}); if(r.ok) showWatch(r.watch); }
async function saveFavFromPicker(){
  const f = $("payloadFile").files[0]; if(!f){ $("payloadLog").textContent = "pick a file first"; return; }
  const fd = new FormData(); fd.append("file", f);
  const r = await api("/api/payloads/add", {method:"POST", body:fd});
  $("payloadLog").textContent = r.ok ? "saved "+f.name+" to favourites" : "error: "+r.error; loadFavs();
}
async function addFavPath(){
  const path = $("favPath").value.trim(); if(!path) return;
  const r = await postJSON("/api/payloads/add", {path});
  if(!r.ok) alert("error: "+r.error); else $("favPath").value = "";
  loadFavs();
}
async function updFav(id, ch){ const r = await postJSON("/api/payloads/update", {id, ...ch}); if(!r.ok){ alert("error: "+r.error); loadFavs(); } }
async function delFav(id){ if(!confirm("Remove this payload from favourites?")) return; await postJSON("/api/payloads/delete", {id}); loadFavs(); }
async function sendFav(id, btn){
  btn.disabled = true; $("payloadLog").textContent = "waiting for the loader and sending…";
  try{
    const r = await postJSON("/api/payloads/send", {id, target:TARGET, wait:true, wait_timeout:60});
    $("payloadLog").textContent = r.ok ? `sent ${r.name} (${r.sent} bytes, ${r.attempts} attempt${r.attempts==1?"":"s"})` : "error: "+r.error;
  }finally{ btn.disabled = false; }
}
setInterval(() => { if(!$("view-payload").classList.contains("hidden")) api("/api/payloads").then(r => r.ok && showWatch(r.watch)); }, 5000);

// ============================================================ THEME
const THEME_ICON = {auto:"◐ Auto", dark:"☾ Dark", light:"☀ Light"};
function themeSetting(){ return (CFG && CFG.app && CFG.app.theme) || "auto"; }
function applyTheme(){
  const t = themeSetting();
  try{ localStorage.setItem("theme", t); }catch(e){}
  const eff = t === "auto" ? (matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark") : t;
  document.documentElement.dataset.theme = eff;
  $("themeBtn").textContent = THEME_ICON[t];
  $("themeBtn").title = "Theme: " + t + " (click to change)";
}
async function cycleTheme(){
  if(!CFG || !CFG.app) return;            // settings not loaded yet
  const next = {auto:"dark", dark:"light", light:"auto"}[themeSetting()];
  CFG.app.theme = next; applyTheme();
  await postJSON("/api/config", {app:{theme:next}});
  if($("app_theme")) $("app_theme").value = next;
}
(() => {   // follow the system theme while on "auto" (older Safari only has addListener)
  const mq = matchMedia("(prefers-color-scheme: light)"), fn = () => { if(CFG && themeSetting()==="auto") applyTheme(); };
  try{ mq.addEventListener ? mq.addEventListener("change", fn) : mq.addListener(fn); }catch(e){}
})();

// ============================================================ UPDATE CHECK
async function checkUpdate(force){
  let r; try{ r = await api("/api/update" + (force ? "?force=1" : "")); }catch(e){ return; }
  $("verLabel").textContent = "v" + r.current; $("appVersion").textContent = "v" + r.current;
  const b = $("updBadge");
  if(r.ok && r.enabled && r.newer){
    b.textContent = "Update available: v" + r.latest; b.href = r.url; b.classList.remove("hidden");
  } else b.classList.add("hidden");
  $("updStatus").textContent = !r.enabled ? "update check is off" : !r.ok ? r.error
    : r.newer ? "v" + r.latest + " is available" : "you have the latest version";
  const ib = $("updInstallBtn");
  if(ib) ib.classList.toggle("hidden", !(r.ok && r.enabled && r.newer && r.installable));
}
async function installUpdate(btn){
  if(!confirm("Download the new version, close this one and start the new one? (Your settings and data stay; the old .exe is kept.)")) return;
  btn.disabled = true; $("updStatus").textContent = "downloading the update…";
  let r; try{ r = await api("/api/update/install", {method: "POST"}); }catch(e){ r = {ok: false, error: String(e)}; }
  if(!r.ok){ btn.disabled = false; $("updStatus").textContent = "error: " + r.error; return; }
  $("updStatus").textContent = "v" + r.version + " downloaded" + (r.checked ? " and checked" : "") + " — restarting, this page reloads in a few seconds…";
  const t0 = Date.now();
  const poll = async () => {
    try{ const v = await api("/api/update"); if(v.current === r.version){ location.reload(); return; } }catch(e){}
    if(Date.now() - t0 < 60000) setTimeout(poll, 2000);
    else $("updStatus").textContent = "the new version didn't come up — start " + r.file + " yourself";
  };
  setTimeout(poll, 4000);
}

// ============================================================ CONSOLE DISCOVERY
function svcText(c){ return Object.entries(c.ports).map(([p, n]) => n + " (" + p + ")").join(" · "); }
async function runDiscover(statusEl, btn){
  btn.disabled = true; statusEl.textContent = "searching your network (a few seconds)…";
  try{
    const r = await api("/api/discover");
    statusEl.textContent = !r.ok ? "error: " + r.error :
      (r.consoles.length ? r.consoles.length + " found" : "nothing found") + " on " + (r.networks.join(", ") || "this PC's network") + " in " + r.secs + " s";
    return r.ok ? r.consoles : [];
  }catch(e){ statusEl.textContent = "error: " + e; return []; }
  finally{ btn.disabled = false; }
}
async function findConsoles(){
  const list = await runDiscover($("findStatus"), $("findBtn"));
  $("findRows").innerHTML = list.map((c, i) => `<tr>
      <td class="mono">${H(c.ip)}</td><td>${H(svcText(c))}${c.banner ? `<div class="muted">${H(c.banner)}</div>` : ""}</td>
      <td style="white-space:nowrap"><button class="act mini" onclick="useFound(${i},'ps4')">Use for PS4</button>
        <button class="ghost mini" onclick="useFound(${i},'ps5')">Use for PS5</button></td></tr>`).join("")
    || "<tr><td class='muted'>No console answered. Check it's on, the HEN is loaded and FTP is enabled, or enter the IP below.</td></tr>";
  window.FOUND = list;
}
function useFound(i, t){
  const c = window.FOUND[i]; $(t + "_ip").value = c.ip;
  if(c.ftp_port) $(t + "_ftp_port").value = c.ftp_port;
  $("setLog").textContent = c.ip + " filled in for " + t.toUpperCase() + ". Press Save settings.";
  $(t + "_ip").scrollIntoView({behavior:"smooth", block:"center"});
}

// ============================================================ FIRST-RUN SETUP
let SU_TARGET = "ps4", SU_FOUND = [];
const SU_DEFAULT_FTP = {ps4:2121, ps5:1337};
function openSetup(){
  $("setup").classList.remove("hidden");
  suSelect(SU_TARGET);
  const c = CFG[SU_TARGET]; $("suIp").value = CFG.app.setup_done ? c.ip : ""; $("suFtp").value = c.ftp_port;
}
function suSelect(t){
  SU_TARGET = t; $("suHint").textContent = "";
  $("suTarget").querySelectorAll("button").forEach(b => b.classList.toggle("on", b.dataset.t === t));
  $("suFtp").value = (CFG[t] && CFG.app.setup_done) ? CFG[t].ftp_port : SU_DEFAULT_FTP[t];
}
document.querySelectorAll("#suTarget button").forEach(b => b.onclick = () => suSelect(b.dataset.t));
async function setupFind(){
  SU_FOUND = await runDiscover($("suFindStatus"), $("suFindBtn"));
  const pref = SU_FOUND.filter(c => !c.guess || c.guess === SU_TARGET).concat(SU_FOUND.filter(c => c.guess && c.guess !== SU_TARGET));
  SU_FOUND = pref;
  $("suFound").innerHTML = SU_FOUND.map((c, i) => `<button onclick="suPick(${i})" data-i="${i}">
      <span><span class="ip">${H(c.ip)}</span> ${c.guess ? `<span class="badge">${c.guess.toUpperCase()}</span>` : ""}
      <div class="svc">${H(svcText(c))}</div></span><span class="muted">use this</span></button>`).join("")
    || "<div class='muted'>No console answered. Check that it's on and its HEN with FTP is running, then search again, or type the IP below.</div>";
  if(SU_FOUND.length === 1) suPick(0);
}
function suPick(i){
  const c = SU_FOUND[i]; $("suIp").value = c.ip;
  if(c.ftp_port) $("suFtp").value = c.ftp_port;
  $("suFound").querySelectorAll("button").forEach(b => b.classList.toggle("sel", +b.dataset.i === i));
  // never switch the console the user picked; just point out a likely mismatch
  $("suHint").textContent = c.guess && c.guess !== SU_TARGET
    ? `This looks like a ${c.guess.toUpperCase()}. If so, pick ${c.guess.toUpperCase()} in step 1.` : "";
  setupTest();
}
async function setupTest(){
  const body = {ip:$("suIp").value.trim(), ftp_port:$("suFtp").value.trim()};
  if(SU_TARGET === "ps4") body.ps4debug_port = CFG.ps4.ps4debug_port || 744;
  $("suTest").innerHTML = "<div class='muted'>testing…</div>";
  const r = await postJSON("/api/setup/test", body);
  if(!r.ok){ $("suTest").innerHTML = `<div class="badge bad">${H(r.error)}</div>`; return false; }
  const line = (ok, txt) => `<div><span class="dot ${ok ? "up" : "down"}"></span>${txt}</div>`;
  const f = r.ports.ftp_port, d = r.ports.ps4debug_port;
  $("suTest").innerHTML = line(r.ping, r.ping ? "console answers on the network" : "no answer to ping (some routers block it; FTP below is what matters)")
    + line(f && f.open, f && f.open ? `FTP is open on port ${f.port}${f.banner ? " · " + H(f.banner) : ""}` : `FTP port ${f ? f.port : "?"} is closed. Enable FTP in GoldHEN/etaHEN or check the port`)
    + (d ? line(d.open, d.open ? "PS4Debug is running" : "PS4Debug isn't running (only needed for memory tools; send its payload later)") : "");
  return !!(f && f.open);
}
async function setupFinish(save){
  const log = $("suLog"); log.classList.remove("hidden");
  const body = {app:{setup_done:true}};
  if(save){
    const ip = $("suIp").value.trim();
    if(!ip){ log.textContent = "enter the console's IP, or press Skip for now"; return; }
    body[SU_TARGET] = {ip, ftp_port:$("suFtp").value.trim()};
  }
  const r = await postJSON("/api/config", body);
  if(!r.ok){ log.textContent = "error: " + r.error; return; }
  CFG = r.config; updateTargetInfo(); $("payloadPort").value = CFG[TARGET].payload_port;
  if(save && TARGET !== SU_TARGET) document.querySelector(`#targetSeg button[data-t=${SU_TARGET}]`).click();
  $("setup").classList.add("hidden"); log.classList.add("hidden");
  refreshStatus(); if(!$("view-settings").classList.contains("hidden")) fillSettings();
}

window.onConfig = () => {
  applyTheme(); loadProfiles();
  api("/api/config").then(r => { if(r.version){ $("verLabel").textContent = "v" + r.version; $("appVersion").textContent = "v" + r.version; } });
  checkUpdate();
  if(!CFG.app.setup_done) openSetup();
};
if(CFG) window.onConfig();   // config arrived before this script finished loading

// ============================================================ POINTER SCAN
let PTR = null, PTR_CTRL = null, PTR_RESULTS = [];
function ptrText(p){ const o = p.offsets; return `[${p.module}+${p.offset}]` + o.map((x, i) => i === o.length - 1 ? ` → +${x}` : ` → [+${x}]`).join(""); }
function ptrBusy(on){ $("ptrMapBtn").disabled = on; $("ptrStopBtn").disabled = !on; $("ptrBarWrap").classList.toggle("hidden", !on);
  $("ptrFindBtn").disabled = on || !PTR; $("ptrCheckBtn").disabled = on || !PTR; }
async function ptrBuildMap(){
  if(PTR_CTRL) return;
  const pid = $("ptrPid").value.trim() || $("scanPid").value.trim() || $("memPid").value.trim();
  if(!/^\d+$/.test(pid)){ $("ptrMapStatus").textContent = "enter the game's PID (Process list → use PID)"; return; }
  $("ptrPid").value = pid; PTR = null; PTR_RESULTS = []; $("ptrRows").innerHTML = "";
  const ctrl = new AbortController(); PTR_CTRL = ctrl; ptrBusy(true); $("ptrBar").style.width = "0%";
  try{
    await streamJSON("/api/ps4/pointers/map", {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify({pid}), signal:ctrl.signal}, m => {
      if(m.progress){ const p = m.progress; $("ptrBar").style.width = (p.done/p.total*100).toFixed(1)+"%";
        $("ptrMapStatus").textContent = `reading ${p.region}… ${SZ(p.done)} of ${SZ(p.total)} · ${p.pointers.toLocaleString()} pointers · ${p.secs}s`; }
      else if(m.done){ const d = m.done;
        if(!d.ok){ $("ptrMapStatus").textContent = "error: "+d.error; return; }
        PTR = {...d, pid};
        $("ptrMapStatus").textContent = `pointer map ready: ${d.pointers.toLocaleString()} pointers in ${SZ(d.scanned)}, ${d.modules} modules · ${d.secs}s`
          + (d.truncated ? " (stopped at the size limit)" : "");
        if(!$("ptrNewPid").value) $("ptrNewPid").value = pid; }
    });
  }catch(e){ $("ptrMapStatus").textContent = e.name === "AbortError" ? "stopped" : "error: "+e; }
  finally{ PTR_CTRL = null; ptrBusy(false); }
}
function ptrStop(){ if(PTR_CTRL) PTR_CTRL.abort(); }
function ptrRender(list, note){
  PTR_RESULTS = list;
  $("ptrStatus").textContent = note;
  $("ptrRows").innerHTML = list.map((p, i) => `<tr><td class="mono">${H(p.text)}</td>
    <td style="white-space:nowrap"><button class="ghost mini" onclick="ptrSave(${i})">☆ Save</button>
    <button class="ghost mini" onclick="navigator.clipboard && navigator.clipboard.writeText(PTR_RESULTS[${i}].text)">Copy</button></td></tr>`).join("")
    || "<tr><td colspan=2 class='muted'>no paths. Try a larger depth or max offset.</td></tr>";
}
async function ptrFind(){
  if(!PTR) return;
  const addr = $("ptrAddr").value.trim(); if(!addr){ $("ptrAddr").focus(); return; }
  $("ptrFindBtn").disabled = true; $("ptrStatus").textContent = "searching…";
  try{
    const r = await postJSON("/api/ps4/pointers/search", {id:PTR.id, addr, depth:$("ptrDepth").value, max_offset:$("ptrMaxOff").value});
    if(!r.ok){ $("ptrStatus").textContent = "error: "+r.error; return; }
    ptrRender(r.results, `${r.count.toLocaleString()} path${r.count==1?"":"s"}${r.capped ? " (first 2000)" : ""} in ${r.secs}s`
      + (r.count > 1 ? ". Restart the game, find the value again, then keep only the paths that still lead to it." : ""));
  }finally{ $("ptrFindBtn").disabled = !PTR; }
}
async function ptrCheck(){
  if(!PTR) return;
  const pid = $("ptrNewPid").value.trim(), addr = $("ptrNewAddr").value.trim();
  if(!/^\d+$/.test(pid) || !addr){ $("ptrStatus").textContent = "enter the new PID and the value's new address"; return; }
  $("ptrCheckBtn").disabled = true; $("ptrStatus").textContent = "checking every path…";
  try{
    const r = await postJSON("/api/ps4/pointers/check", {id:PTR.id, pid, addr});
    if(!r.ok){ $("ptrStatus").textContent = "error: "+r.error; return; }
    ptrRender(r.results, `${r.count} of ${r.before} paths still lead to ${addr}` + (r.count ? ". ☆ Save one to Saved addresses." : ""));
  }finally{ $("ptrCheckBtn").disabled = !PTR; }
}
async function ptrSave(i){
  const p = PTR_RESULTS[i]; if(!p) return;
  const pid = $("ptrNewPid").value.trim() || PTR.pid, addr = $("ptrNewAddr").value.trim() || $("ptrAddr").value.trim();
  const r = await postJSON("/api/cheats/add", {pid, addr, type:$("scanType").value || "i32", label:"via "+p.module, pointer:{module:p.module, offset:p.offset, offsets:p.offsets}});
  $("ptrStatus").textContent = r.ok ? "saved to Saved addresses. After a restart, put the new PID in and press ↻ Re-find." : "error: "+r.error;
  loadCheats(true);
}
async function refindCheat(id, btn){
  const pid = btn.closest("tr").querySelector(".cpid").value.trim();
  const r = await postJSON("/api/cheats/refind", {id, pid});
  $("cheatMsg").textContent = r.ok ? r.message : "error: "+r.error;
  loadCheats(true);
}

// ============================================================ HOMEBREW STORE
let STORE = [], STORE_SHOW = 60, STORE_LOADED = false;
window.view_store = () => {
  if(!STORE_LOADED) loadStore(false);
  else gamesIfEmpty().then(() => { if(STORE.length) renderStore(); });   // "installed" marks for this console
  rpiCheckQuiet(); };
async function rpiCheckQuiet(){ const r = await api("/api/rpi/status"); RPI_OK = !!(r.ok && r.available); if(STORE.length) renderStore(); }
async function loadStore(refresh){
  if(refresh) $("storeStatus").textContent = "downloading the catalog…";
  $("storeLoadBtn").disabled = true; $("storeSettingsBtn").classList.add("hidden");
  try{
    // installed marks come from the console's game list: fetch it alongside, never wait for it
    gamesIfEmpty().then(() => { if(STORE.length) renderStore(); });
    const r = await api("/api/store" + (refresh ? "?refresh=1" : ""));
    if(!r.ok){ $("storeStatus").textContent = "error: " + r.error; $("storeSettingsBtn").classList.remove("hidden"); return; }
    STORE_LOADED = true;
    if(!r.loaded){ $("storeStatus").textContent = `press Load catalog to download it from ${r.source}`; return; }
    STORE = r.items; STORE_SHOW = 60;
    ["storeFilter", "storeKind", "storeUpdWrap"].forEach(id => $(id).classList.remove("hidden"));   // only useful once there's a catalog
    const kinds = [...new Set(STORE.map(i => i.kind).filter(Boolean))].sort();
    $("storeKind").innerHTML = `<option value="">all types</option>` + kinds.map(k => `<option>${H(k)}</option>`).join("");
    $("storeStatus").textContent = `catalog from ${r.source}, updated ${r.updated}`;
    renderStore();
  }finally{ $("storeLoadBtn").disabled = false; $("storeLoadBtn").textContent = STORE.length ? "Reload catalog" : "Load catalog"; }
}
function renderStore(){
  const q = $("storeFilter").value.trim().toLowerCase(), k = $("storeKind").value;
  const inst = Object.fromEntries(GAMES.map(g => [g.id, g.patch_version || g.version]));
  const upd = $("storeUpd").checked;
  const list = STORE.filter(i => (!k || i.kind === k) && (!q || (i.name+" "+i.author+" "+i.desc+" "+i.id).toLowerCase().includes(q))
    && (!upd || (inst[i.id] != null && vcmp(i.version, inst[i.id]) > 0)));
  $("storeSummary").textContent = `· ${list.length} of ${STORE.length}`;
  $("storeGrid").innerHTML = list.slice(0, STORE_SHOW).map(i => {
    const have = inst[i.id];
    const badge = have == null ? "" : (vcmp(i.version, have) > 0 ? `<span class="badge warn">installed ${H(have)} · ${H(i.version)} available</span>` : `<span class="badge ok">installed</span>`);
    return `<div class="game">
      ${i.image ? `<img src="${H(i.image)}" alt="" loading="lazy" referrerpolicy="no-referrer" onerror="this.outerHTML='<div class=noicon></div>'">` : `<div class="noicon"></div>`}
      <div style="min-width:0">
        <div class="t">${H(i.name)}</div>
        <div class="m">${H(i.id)} · v${H(i.version || "?")}${i.author ? " · " + H(i.author) : ""}${i.size ? " · " + H(i.size) : ""}</div>
        ${badge ? `<div class="m">${badge}</div>` : ""}
        <div class="muted" style="font-size:12px;margin-top:3px;max-height:4.2em;overflow:hidden">${H(i.desc)}</div>
        <div class="b">
          ${RPI_OK ? `<button class="act" onclick="storeInstall(${A(i.id)}, this)">Install on PS4</button>` : ""}
          <button class="ghost mini" onclick="storeDownload(${A(i.id)}, this)" title="save the .pkg in your package folder, then send it from the Packages page">Download to PC</button>
          <a class="ghost btnlink mini" href="${H(i.package)}" target="_blank" rel="noopener noreferrer" style="padding:3px 9px;border-radius:6px">.pkg link</a>
        </div>
      </div></div>`; }).join("") || `<div class='muted'>${upd ? (GAMES.length ? "all your homebrew from this store is up to date" : "reading the console's installed apps…") : "nothing matches"}</div>`;
  $("storeMore").classList.toggle("hidden", list.length <= STORE_SHOW);
}
function vcmp(a, b){
  const x = String(a||"").match(/\d+/g) || [], y = String(b||"").match(/\d+/g) || [];
  for(let i = 0; i < Math.max(x.length, y.length); i++){ const d = (+x[i]||0) - (+y[i]||0); if(d) return d; }
  return 0;
}
let STORE_DL = false;
async function storeDownload(id, btn){
  if(STORE_DL){ alert("A download is already running."); return; }
  STORE_DL = true; btn.disabled = true;
  const log = $("storeDlLog"); log.classList.remove("hidden"); log.textContent = "starting the download…";
  let name = id, total = 0;
  try{
    await streamJSON("/api/store/download", {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify({id})}, m => {
      if(m.done && typeof m.done === "object"){ log.textContent = "error: " + (m.done.error || "failed"); return; }
      if(m.name){ name = m.name; total = m.total || 0; }
      if(m.got != null && !m.finished) log.textContent = `downloading ${name}: ${SZ(m.got)}` + (total ? ` of ${SZ(total)} (${Math.floor(m.got * 100 / total)}%)` : "");
      if(m.error) log.textContent = "error: " + m.error;
      if(m.finished){ log.textContent = `saved ${m.name} (${SZ(m.got)}) to ${m.file}. Send it to the console from the Packages page.`; PKGS = []; }
    });
  }catch(e){ log.textContent = "error: " + e; }
  finally{ STORE_DL = false; btn.disabled = false; }
}
async function storeInstall(id, btn){
  if(RPI_TASK != null){ alert("An install is already running (see Packages)."); return; }
  btn.disabled = true;
  const r = await postJSON("/api/store/install", {id});
  btn.disabled = false;
  if(!r.ok){ alert(r.error); return; }
  document.querySelector("nav button[data-view=packages]").click();
  $("pkgUpload").classList.remove("hidden"); $("pkgUpName").textContent = "Installing " + r.name + " from the store";
  $("pkgUpBar").style.width = "0%"; $("pkgUpInfo").textContent = "the console is downloading it…";
  RPI_TASK = r.task_id; rpiPoll();
}

// ============================================================ GOLDHEN: PLUGINS + KERNEL LOG
let PLG = null;
// which console the shown plugin list came from: buttons never act on another one
const plgWhere = consoleKey;
const plgStale = () => !PLG || PLG.where !== plgWhere();
async function loadPlugins(msg){     // msg: what to show once the list is back (a result, an error)
  const where = plgWhere();
  PLG = null; $("plgRows").innerHTML = ""; $("plgLog").textContent = (msg ? msg + " · " : "") + "reading /data/GoldHEN…";
  await gamesIfEmpty();
  const r = await api("/api/plugins?target="+TARGET);
  if(where !== plgWhere()) return;                       // switched console meanwhile: a newer load is coming
  if(!r.ok){ $("plgLog").textContent = (msg ? msg + " · " : "") + "error: "+r.error; return; }
  PLG = r; PLG.where = where; $("plgLog").textContent = msg || "";
  const keep = $("plgSection").value || "default";
  const ids = [...new Set([...r.order.filter(s => s !== "default"), ...GAMES.filter(g => g.kind === "game" || g.saves).map(g => g.id)])];
  $("plgSection").innerHTML = `<option value="default">All games [default]</option>` +
    ids.map(id => `<option value="${H(id)}">${H(gameTitle(id))} [${H(id)}]${r.sections[id] ? " ●" : ""}</option>`).join("");
  $("plgSection").value = [...$("plgSection").options].some(o => o.value === keep) ? keep : "default";
  renderPlugins();
}
function renderPlugins(){
  if(!PLG) return;
  const sec = $("plgSection").value, on = PLG.sections[sec] || {};
  const elsewhere = p => Object.entries(PLG.sections).filter(([s, m]) => s !== sec && m[p]).map(([s]) => s === "default" ? "all games" : gameTitle(s));
  const active = Object.values(PLG.sections).reduce((n, m) => n + Object.values(m).filter(Boolean).length, 0);
  $("plgSummary").textContent = `· ${PLG.plugins.length} installed · ${active} turned on`;
  $("plgRows").innerHTML = PLG.plugins.map(p => `<tr><td class="mono">${H(p.name)}</td><td>${SZ(p.size)}</td>
    <td><input type="checkbox" ${on[p.path] ? "checked" : ""} onchange="setPlugin(${A(p.name)}, this)"></td>
    <td class="muted">${H(elsewhere(p.path).join(", "))}</td>
    <td><button class="ghost danger mini" onclick="deletePlugin(${A(p.name)})">✕</button></td></tr>`).join("")
    || "<tr><td colspan=5 class='muted'>no plugins in /data/GoldHEN/plugins yet. Add one above (see GoldHEN_Plugins_Repository).</td></tr>";
  $("plgIni").textContent = PLG.ini || "(no plugins.ini yet: it's created when you turn a plugin on)";
}
async function setPlugin(name, box){
  if(plgStale()){ box.checked = !box.checked; loadPlugins(); return; }
  box.disabled = true;
  const sec = $("plgSection").value;
  const r = await postJSON("/api/plugins/set", {target:TARGET, section:sec, plugin:name, enabled:box.checked});
  box.disabled = false;
  if(!r.ok){ box.checked = !box.checked; $("plgLog").textContent = "error: "+r.error; return; }
  loadPlugins(`${name} ${box.checked ? "on" : "off"} for ${sec === "default" ? "all games" : gameTitle(sec)}. Starts with the game's next launch.`);
}
async function uploadPlugin(){
  const f = $("plgFile").files[0]; if(!f){ $("plgLog").textContent = "pick a .prx file"; return; }
  const fd = new FormData(); fd.append("file", f); fd.append("target", TARGET);
  const r = await api("/api/plugins/upload", {method:"POST", body:fd});
  $("plgFile").value = "";
  loadPlugins(r.ok ? `added ${r.name}. Tick it below to turn it on.` : "error: "+r.error);
}
async function deletePlugin(name){
  if(plgStale()){ loadPlugins(); return; }
  if(!confirm(`Delete ${name} from the console? It's also removed from plugins.ini.`)) return;
  const r = await postJSON("/api/plugins/delete", {target:TARGET, plugin:name});
  loadPlugins(r.ok ? `deleted ${name}` : "error: "+r.error);
}
// ---- game patches
let PAT = null;                         // {where, title, patches}
window.view_goldhen = () => {
  const where = consoleKey();
  (plgStale() ? loadPlugins() : gamesIfEmpty()).then(() => { if(where === consoleKey()) patchGames(); });
  patchDbInfo();
};
async function patchDbInfo(){
  const r = await api("/api/patches");
  if(!r.ok){ $("patDb").textContent = "· " + r.error; return; }
  window.PAT_TITLES = new Set(r.titles);
  $("patDb").textContent = r.db.have ? `· list from ${new Date(r.db.date*1000).toLocaleDateString()} · ${r.titles.length} games` : "· no patch list yet";
  $("patDbBtn").textContent = r.db.have ? "Update patch list" : "Download patch list";
  patchGames();
}
function patchGames(){
  const sel = $("patGame"), keep = sel.value, have = window.PAT_TITLES || new Set();
  const games = GAMES.filter(g => g.kind === "game" || g.saves).sort((a, b) => (have.has(b.id) - have.has(a.id)) || gameTitle(a.id).localeCompare(gameTitle(b.id)));
  sel.innerHTML = `<option value="">pick a game…</option>` + games.map(g =>
    `<option value="${H(g.id)}">${have.has(g.id) ? "● " : ""}${H(gameTitle(g.id))} [${H(g.id)}]${g.version ? " v" + H(g.version) : ""}</option>`).join("");
  if([...sel.options].some(o => o.value === keep)) sel.value = keep;
}
async function patchesRefresh(btn){
  btn.disabled = true; $("patLog").textContent = "downloading the patch list from GitHub…";
  const r = await api("/api/patches/refresh", {method:"POST"});
  btn.disabled = false;
  $("patLog").textContent = r.ok ? `patch list updated: ${r.games} games (● = has patches)` : "error: " + r.error;
  await patchDbInfo(); if($("patGame").value) loadPatches();
}
async function loadPatches(msg){
  const id = $("patGame").value, where = consoleKey();
  PAT = null; $("patRows").innerHTML = ""; $("patInstallBtn").classList.add("hidden");
  if(!id){ $("patLog").textContent = ""; return; }
  $("patLog").textContent = (msg ? msg + " · " : "") + "reading the console's patches…";
  const r = await api(`/api/patches?target=${TARGET}&title=${encodeURIComponent(id)}`);
  if(where !== consoleKey() || id !== $("patGame").value) return;
  if(!r.ok){ $("patLog").textContent = "error: " + r.error; return; }
  PAT = {where, title:id, patches:r.patches};
  const b = $("patInstallBtn");
  b.classList.toggle("hidden", !r.in_db || (r.on_console && !r.db_differs));
  b.textContent = r.on_console ? "Update the console's patches" : "Copy patches to the console";
  const ver = (GAMES.find(g => g.id === id) || {}).version || "";
  const notes = [];
  if(msg) notes.push(msg);
  if(!r.on_console) notes.push(r.in_db ? "the console has no patches for this game yet: copy them over" : r.db.have ? "no patches for this game in the list" : "download the patch list first");
  if(r.on_console && !r.plugin) notes.push("game_patch.prx isn't in /data/GoldHEN/plugins: add it and turn it on above, or the patches won't load");
  if(r.patches.length && !r.verified) notes.push("GoldHEN hasn't made switch files for these yet (it does when the game starts with the plugin)");
  $("patLog").textContent = notes.join(" · ");
  $("patRows").innerHTML = r.patches.map(p => `<tr><td><input type="checkbox" ${p.enabled ? "checked" : ""} onchange="setPatch(${A(p.hash)}, this)"></td>
    <td>${H(p.name)}</td><td class="mono" ${ver && p.app_ver && p.app_ver !== "mask" && p.app_ver !== ver ? `style="color:#c90" title="your game is v${H(ver)}"` : ""}>${H(p.app_ver)}</td>
    <td class="muted">${H(p.author)}</td><td class="muted">${H(p.note)}</td></tr>`).join("")
    || (r.on_console ? "<tr><td colspan=5 class='muted'>the patch file has no patches</td></tr>" : "");
}
async function patchesInstall(btn){
  const id = $("patGame").value; if(!id) return;
  if(!PAT || PAT.where !== consoleKey() || PAT.title !== id){ loadPatches(); return; }
  btn.disabled = true;
  const r = await postJSON("/api/patches/install", {target:TARGET, title:id});
  btn.disabled = false;
  loadPatches(r.ok ? "patches copied. Tick the ones you want; they apply the next time the game starts" : "error: " + r.error);
}
async function setPatch(hash, box){
  if(!PAT || PAT.where !== consoleKey()){ box.checked = !box.checked; loadPatches(); return; }
  box.disabled = true;
  const r = await postJSON("/api/patches/set", {target:TARGET, title:PAT.title, hash, enabled:box.checked});
  box.disabled = false;
  if(!r.ok){ box.checked = !box.checked; $("patLog").textContent = "error: " + r.error; return; }
  $("patLog").textContent = `turned ${box.checked ? "on" : "off"}. Applies the next time the game starts.`;
}
// ---- cheat downloads
let CHR = null;
async function loadCheatRepo(btn){
  const where = consoleKey();
  btn.disabled = true; CHR = null; $("chrRows").innerHTML = ""; $("chrLog").textContent = "loading the cheat list…";
  await gamesIfEmpty();
  const ids = GAMES.filter(g => /^[A-Z]{4}\d{5}$/.test(g.id)).map(g => g.id);
  const r = await api(`/api/cheatrepo?console=1&target=${TARGET}&ids=${ids.join(",")}`);
  btn.disabled = false;
  if(where !== consoleKey()) return;
  if(!r.ok){ $("chrLog").textContent = "error: " + r.error; return; }
  CHR = {where, items:r.items};
  $("chrLog").textContent = `${new Set(r.items.map(i => i.id)).size} of your games have cheats (${r.items.length} files; ${r.total} in the repository)`;
  renderCheatRepo();
}
function renderCheatRepo(){
  if(!CHR) return;
  const f = $("chrFilter").value.trim().toLowerCase();
  $("chrRows").innerHTML = CHR.items.filter(i => !f || (gameTitle(i.id) + " " + i.file + " " + i.title).toLowerCase().includes(f)).map(i => {
    const v = (GAMES.find(g => g.id === i.id) || {}).version || "";
    const match = v && v === i.version;
    return `<tr><td>${H(gameTitle(i.id))}</td><td class="mono">${H(i.file)}</td>
      <td class="mono" ${match ? 'style="color:#3a3"' : ""}>${H(i.version)}</td><td class="mono">${H(v)}</td>
      <td>${i.on_console ? '<span class="muted">on the console</span> ' : ""}<button class="${match ? "act" : "ghost"} mini" onclick="getCheat(${A(i.file)}, this)">${i.on_console ? "Download again" : "Download"}</button></td></tr>`;
  }).join("") || "<tr><td colspan=5 class='muted'>no cheats found for your games</td></tr>";
}
async function getCheat(file, btn){
  if(!CHR || CHR.where !== consoleKey()){ $("chrLog").textContent = "the console changed: search again"; return; }
  btn.disabled = true;
  const r = await postJSON("/api/cheatrepo/get", {target:TARGET, file});
  btn.disabled = false;
  if(!r.ok){ $("chrLog").textContent = "error: " + r.error; return; }
  const it = CHR.items.find(i => i.file === file); if(it) it.on_console = true;
  $("chrLog").textContent = `${file} is on the console (${r.mods} cheats)`;
  renderCheatRepo();
}
// ---- trophies
let TRO = null;
async function loadTrophies(btn, user){
  const where = consoleKey();
  if(TARGET !== "ps4"){ $("troLog").textContent = "the trophy viewer is for the PS4"; return; }
  btn.disabled = true; $("troUser").disabled = true; TRO = null; $("troRows").innerHTML = ""; $("troLog").textContent = "copying the trophy database from the PS4…";
  const r = await api("/api/trophies?target=ps4" + (user ? "&user=" + encodeURIComponent(user) : ""));
  btn.disabled = false; $("troUser").disabled = false;
  if(where !== consoleKey()) return;
  if(!r.ok){ $("troLog").textContent = "error: " + r.error; return; }
  TRO = {where, user:r.user, titles:r.titles};
  const sel = $("troUser"); sel.classList.remove("hidden"); $("troFilter").classList.remove("hidden");
  sel.innerHTML = Object.entries(r.users).map(([u, n]) => `<option value="${H(u)}">${H(n)}</option>`).join(""); sel.value = r.user;
  const sum = k => r.titles.reduce((n, t) => n + (Number(t[k]) || 0), 0);
  $("troSummary").textContent = `· ${r.titles.length} games · ${sum("unlocked_trophy_num")} of ${sum("trophy_num")} trophies · ${sum("unlocked_platinum_num")} platinum`;
  $("troLog").textContent = r.note || "click a game to see its trophies";
  renderTrophies();
}
function renderTrophies(){
  if(!TRO) return;
  const f = $("troFilter").value.trim().toLowerCase();
  $("troRows").innerHTML = TRO.titles.filter(t => !f || String(t.title).toLowerCase().includes(f)).map(t => `<tr style="cursor:pointer" onclick="openTrophies(${Number(t.id)}, this)">
    <td>${H(t.title)} <span class="muted mono">${H(t.trophy_title_id || "")}</span></td>
    <td><div style="background:var(--line);border-radius:4px;height:8px;width:120px"><div style="background:#4a8;height:8px;border-radius:4px;width:${Math.min(100, Number(t.progress) || 0)}%"></div></div></td>
    <td>${H(t.unlocked_trophy_num ?? "?")} / ${H(t.trophy_num ?? "?")}</td>
    <td class="mono">${H(t.unlocked_platinum_num ?? 0)} · ${H(t.unlocked_gold_num ?? 0)} · ${H(t.unlocked_silver_num ?? 0)} · ${H(t.unlocked_bronze_num ?? 0)}</td></tr>`).join("")
    || "<tr><td colspan=4 class='muted'>no games</td></tr>";
}
async function openTrophies(id, tr){
  if(!TRO) return;
  const next = tr.nextElementSibling;
  if(next && next.classList.contains("trolist")){ next.remove(); return; }
  const r = await api(`/api/trophies/list?user=${encodeURIComponent(TRO.user)}&id=${id}`);
  const row = document.createElement("tr"); row.className = "trolist";
  const icon = {platinum:"🏆", gold:"🥇", silver:"🥈", bronze:"🥉"};
  row.innerHTML = `<td colspan=4>${!r.ok ? "error: " + H(r.error) : r.trophies.map(t =>
    `<div style="padding:3px 0;${t.unlocked ? "" : "opacity:.55"}">${icon[t.grade] || "·"} <b>${H(t.title)}</b> <span class="muted">${H(t.description || "")}</span>${t.unlocked && t.time_unlocked ? ` <span class="muted mono">${H(String(t.time_unlocked).slice(0, 10))}</span>` : ""}</div>`).join("") || "<span class='muted'>no trophies</span>"}</td>`;
  tr.after(row);
}
// ---- kernel log
let KLOG = [], KLOG_CTRL = null;
const KLOG_MAX = 5000;
function klogMatch(){
  const f = $("klogFilter").value.trim(); if(!f) return () => true;
  const m = f.match(/^\/(.+)\/([a-z]*)$/);
  if(m){ try{ const re = new RegExp(m[1], m[2] || "i"); return l => re.test(l); }catch(e){} }
  const low = f.toLowerCase(); return l => l.toLowerCase().includes(low);
}
function klogRender(){
  const ok = klogMatch(), out = $("klogOut");
  out.textContent = KLOG.filter(e => ok(e.line)).map(e => e.t + "  " + e.line).join("\n")
    || (KLOG_CTRL ? (KLOG.length ? "no lines match the filter" : "connected, waiting for log lines… (the console only logs when something happens: start a game or open a menu)") : "");
  if($("klogFollow").checked) out.scrollTop = out.scrollHeight;
}
async function klogToggle(){
  if(KLOG_CTRL){ KLOG_CTRL.abort(); return; }
  const ctrl = new AbortController(); KLOG_CTRL = ctrl;
  $("klogBtn").textContent = "Disconnect"; $("klogState").textContent = "connecting…";
  let pending = false;
  try{
    await streamJSON("/api/klog?target="+TARGET, {signal:ctrl.signal}, m => {
      if(m.connected){ $("klogState").textContent = "· live from " + m.connected; klogRender(); }
      else if(m.closed) $("klogState").textContent = "· " + m.closed;
      else if(m.done && !m.done.ok) $("klogState").textContent = "· error: " + m.done.error;
      else if(m.line != null){
        KLOG.push(m); if(KLOG.length > KLOG_MAX) KLOG.splice(0, KLOG.length - KLOG_MAX);
        if(!pending){ pending = true; requestAnimationFrame(() => { pending = false; klogRender(); }); }
      }
    });
  }catch(e){ if(e.name !== "AbortError") $("klogState").textContent = "· error: " + e; }
  finally{
    KLOG_CTRL = null; $("klogBtn").textContent = "Connect";
    if(!/error|closed/.test($("klogState").textContent)) $("klogState").textContent = "· disconnected";
  }
}
function klogSave(){
  const blob = new Blob([KLOG.map(e => e.t + "  " + e.line).join("\n")], {type:"text/plain"});
  const a = document.createElement("a"); a.href = URL.createObjectURL(blob);
  a.download = `klog-${new Date().toISOString().slice(0,19).replace(/[:T]/g, "-")}.txt`; a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 1000);
}

// ============================================================ SAVED CONSOLES
let PROFILES = [];
async function loadProfiles(){ const r = await api("/api/profiles"); if(r.ok){ PROFILES = r.profiles; renderConsoleSel(); } }
function renderConsoleSel(){
  if(!CFG) return;
  const mine = PROFILES.filter(p => p.target === TARGET), active = mine.find(p => p.active);
  $("consoleSel").innerHTML = (active ? "" : `<option value="" selected>${TARGET.toUpperCase()} @ ${H(CFG[TARGET].ip)} (not saved)</option>`)
    + mine.map(p => `<option value="${H(p.id)}" ${p.active ? "selected" : ""}>${H(p.name)} · ${H(p.ip)}</option>`).join("")
    + `<option value="__save">＋ Save this console…</option>`
    + (mine.length ? `<option value="__del">✕ Remove a saved console…</option>` : "");
}
async function consoleChosen(sel){
  const v = sel.value;
  if(v === "__save"){
    const name = prompt(`Name for this ${TARGET.toUpperCase()} (${CFG[TARGET].ip}), e.g. "Living room PS4":`);
    if(name && name.trim()){ const r = await postJSON("/api/profiles/save", {target:TARGET, name:name.trim()}); if(!r.ok) alert("error: "+r.error); else PROFILES = r.profiles; }
    renderConsoleSel(); return;
  }
  if(v === "__del"){
    const mine = PROFILES.filter(p => p.target === TARGET);
    const pick = prompt("Remove which saved console? Type its name:\n\n" + mine.map(p => "• " + p.name).join("\n"));
    const p = mine.find(x => pick && x.name.toLowerCase() === pick.trim().toLowerCase());
    if(p){ const r = await postJSON("/api/profiles/delete", {id:p.id}); if(r.ok) PROFILES = r.profiles; }
    else if(pick) alert("No saved console called “" + pick + "”.");
    renderConsoleSel(); return;
  }
  if(!v){ renderConsoleSel(); return; }
  const r = await postJSON("/api/profiles/use", {id:v});
  if(!r.ok){ alert("error: "+r.error); renderConsoleSel(); return; }
  CFG = r.config; updateTargetInfo(); $("payloadPort").value = CFG[TARGET].payload_port;   // also clears the old console's lists
  await loadProfiles();
  document.querySelector("nav button.on").click();  // refresh the page being viewed
}
(() => {   // keep the menu in step with the PS4/PS5 switch and saved settings
  const _uti = updateTargetInfo;
  let last = CFG ? consoleKey() : null;
  updateTargetInfo = function(){
    _uti(); renderConsoleSel();
    const where = consoleKey();
    if(last !== null && where !== last){
      // another console (PS4/PS5 switch, saved console, new address in Settings):
      // forget everything read from the old one, so no button acts on it with old IDs.
      // The page being viewed reloads (the switch re-runs its view).
      UPDATES = {}; GAMES = []; SAVES_GAME = null; PLG = null; CAPS_TARGET = null;
      PAT = null; CHR = null; TRO = null; $("patRows").innerHTML = ""; $("chrRows").innerHTML = ""; $("troRows").innerHTML = "";
      $("troSummary").textContent = ""; $("troUser").classList.add("hidden");
      $("patInstallBtn").classList.add("hidden"); $("patGame").innerHTML = `<option value="">pick a game…</option>`; $("patLog").textContent = "";
      $("savesCard").classList.add("hidden"); $("gamesGrid").innerHTML = ""; $("gamesSummary").textContent = "";
    }
    last = where;
  };
})();

// ============================================================ PAGE LIFETIME
// The dashboard stops when its last page is closed (unless "Keep running in
// the background" is on), so tell it this page is open, and when it closes.
const PAGE_ID = Math.random().toString(36).slice(2) + Date.now().toString(36);
function heartbeat(hidden, revive){
  fetch("/api/heartbeat", {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify({page:PAGE_ID, hidden:!!hidden, revive:!!revive})})
    .then(() => { const b = document.getElementById("stoppedBanner"); if(b) b.remove(); })
    .catch(() => {
      // the dashboard isn't running any more (closed with its last page, or its window was closed)
      if(document.getElementById("stoppedBanner")) return;
      const b = document.createElement("div"); b.id = "stoppedBanner";
      b.style.cssText = "position:fixed;left:50%;top:12px;transform:translateX(-50%);z-index:90;background:var(--danger);color:#fff;padding:10px 16px;border-radius:10px;font-weight:600;box-shadow:0 6px 20px #0006;max-width:92vw";
      b.textContent = "The dashboard has stopped. Start it again (PS-Homebrew-Dashboard.exe or start.bat), then reload this page.";
      document.body.appendChild(b);
    });
}
let LEAVING = false;
heartbeat(document.hidden);
// keep heartbeating in the background too (browsers slow it to about once a minute);
// "hidden" tells the dashboard this page may go quiet for a while without being closed
setInterval(() => { if(!LEAVING) heartbeat(document.hidden); }, 15000);
document.addEventListener("visibilitychange", () => {
  if(LEAVING) return;                      // the page is closing: the goodbye below is what counts
  if(!document.hidden){ heartbeat(false); return; }
  // going to the background (phone locked, other tab): the browser may freeze this page
  try{ navigator.sendBeacon("/api/heartbeat", new Blob([JSON.stringify({page:PAGE_ID, hidden:true})], {type:"application/json"})); }catch(e){}
});
window.addEventListener("pagehide", () => {
  LEAVING = true;
  try{ navigator.sendBeacon("/api/bye", new Blob([JSON.stringify({page:PAGE_ID})], {type:"application/json"})); }catch(e){}
});
window.addEventListener("pageshow", e => { if(e.persisted){ LEAVING = false; heartbeat(false, true); } });   // back/forward cache

// ============================================================ PHONE ACCESS
let ACC_TIMER = null;
window.view_settings = () => loadAccess();
function showAccess(r){
  if(!r.ok){ $("accState").textContent = r.error ? "· " + r.error : ""; $("accOn").disabled = true; return; }
  $("accOn").checked = r.enabled; $("accBody").classList.toggle("hidden", !r.enabled && !r.listening);
  $("accState").textContent = r.listening ? "· on" : r.enabled ? "· restart the dashboard to start" : "· off";
  $("accRestart").textContent = r.enabled && !r.listening ? "Close the dashboard window and start it again to turn phone access on. Windows may ask to allow it on private networks: allow it."
    : !r.enabled && r.listening ? "Restart the dashboard to turn phone access off. Until then paired devices still work." : "";
  $("accUrls").textContent = r.urls.join("  ·  ") || "no home network found";
  $("accCode").textContent = r.code || "";
  $("accCodeInfo").textContent = r.code ? ` valid for ${Math.ceil(r.code_secs/60)} min · type it on the phone` : "";
  $("accDevices").innerHTML = r.devices.map(d => `<tr><td>${H(d.name.length > 60 ? d.name.slice(0, 60) + "…" : d.name)}</td><td>${H(when(d.created))}</td><td>${H(when(d.last))}</td>
    <td><button class="ghost danger mini" onclick="removeDevice(${A(d.id)})">Remove</button></td></tr>`).join("")
    || "<tr><td colspan=4 class='muted'>no paired devices</td></tr>";
  clearTimeout(ACC_TIMER);
  if(r.code && !$("view-settings").classList.contains("hidden")) ACC_TIMER = setTimeout(loadAccess, 15000);
}
async function loadAccess(){ showAccess(await api("/api/access")); }
async function setAccess(on){ showAccess(await postJSON("/api/access", {enabled:on})); }
async function newPairCode(){ showAccess(await postJSON("/api/access/code", {})); }
async function removeDevice(id){ if(confirm("Remove this device? It will need a new pairing code.")) showAccess(await postJSON("/api/access/remove", {id})); }

// ============================================================ CHEAT FILES
let CF = [], CF_STATE = {};
async function cfLoad(){
  const r = await api("/api/cheatfiles"); if(!r.ok) return;
  const keep = $("cfSelect").value; CF = r.files;
  $("cfSelect").innerHTML = CF.map(f => `<option value="${H(f.id)}">${H(f.title || f.title_id || f.source)} ${H(f.title_id)} v${H(f.version || "?")}</option>`).join("")
    || "<option value=''>no cheat files yet</option>";
  if(CF.some(f => f.id === keep)) $("cfSelect").value = keep;
  cfRender();
}
function cfRender(){
  const f = CF.find(x => x.id === $("cfSelect").value);
  if(!f){ $("cfInfo").textContent = ""; $("cfRows").innerHTML = ""; return; }
  $("cfInfo").textContent = `${f.title || "?"} · ${f.title_id || "?"} v${f.version || "?"} · ${f.process} · ${f.mods.length} cheat${f.mods.length==1?"":"s"}`
    + (f.credits && f.credits.length ? " · by " + f.credits.join(", ") : "") + ` · from ${f.source}`;
  $("cfRows").innerHTML = f.mods.map((m, i) => { const st = CF_STATE[f.id + ":" + i];
    return `<tr><td>${H(m.name)} <span class="muted">${m.patches} patch${m.patches==1?"":"es"}</span>${st ? ` <span class="badge ${st === "on" ? "ok" : ""}">${st}</span>` : ""}</td>
    <td style="white-space:nowrap"><button class="act mini" onclick="cfApply(${i},true,this)">On</button> <button class="ghost mini" onclick="cfApply(${i},false,this)">Off</button></td></tr>`; }).join("");
}
async function cfImport(){
  const file = $("cfFile").files[0]; if(!file){ $("cfLog").textContent = "pick a .json, .shn or .cht file"; return; }
  const fd = new FormData(); fd.append("file", file); fd.append("pid", $("cfPid").value.trim() || $("memPid").value.trim());
  const r = await api("/api/cheatfiles/import", {method:"POST", body:fd});
  if(!r.ok){ $("cfLog").textContent = "error: "+r.error; return; }
  if(r.kind === "saved"){ $("cfLog").textContent = r.message; loadCheats(true); return; }
  $("cfLog").textContent = `imported ${r.mods} cheat${r.mods==1?"":"s"}` + (r.skipped ? ` (${r.skipped} skipped: unsupported format)` : "");
  await cfLoad(); $("cfSelect").value = r.id; cfRender();
}
async function cfDelete(){
  const id = $("cfSelect").value; if(!id || !confirm("Remove this cheat file from the dashboard?")) return;
  await postJSON("/api/cheatfiles/delete", {id}); cfLoad();
}
async function cfApply(i, on, btn){
  const id = $("cfSelect").value, pid = $("cfPid").value.trim() || $("memPid").value.trim();
  if(!/^\d+$/.test(pid)){ $("cfLog").textContent = "put the game's PID in (Process list → use PID on eboot.bin)"; return; }
  if(!editAcked()){ $("editWarn").scrollIntoView({behavior:"smooth", block:"center"}); $("editWarn").classList.remove("ack");
    $("cfLog").textContent = "read the memory editor warning and tick “I understand” first"; return; }
  $("cfPid").value = pid; btn.disabled = true;
  let body = {id, mod:i, on, pid}, r;
  try{
    r = await postJSON("/api/cheatfiles/apply", body);
    for(let k = 0; k < 3 && !r.ok && r.need_confirm; k++){
      if(!confirm(r.error+"\n\nContinue anyway?")){ r = {ok:false, error:"cancelled"}; break; }
      body = {...body, ["allow_" + r.need_confirm]: true};
      r = await postJSON("/api/cheatfiles/apply", body);
    }
  }finally{ btn.disabled = false; }
  const f = CF.find(x => x.id === id), name = f ? f.mods[i].name : "cheat";
  if(r.ok){ CF_STATE[id + ":" + i] = on ? "on" : "off"; $("cfLog").textContent = `${name}: ${on ? "on" : "off"} (${r.applied} patch${r.applied==1?"":"es"} written)`; }
  else $("cfLog").textContent = "error: " + r.error + (r.applied ? ` (${r.applied} patch${r.applied==1?"":"es"} were already written; see Write history to undo)` : "");
  cfRender(); loadWrites();
}

// ============================================================ AUTOMATIC SAVE BACKUPS
let AB = null, AB_TIMER = null;
async function loadAutoBackup(){
  const r = await api("/api/autobackup"); if(!r.ok){ $("abLog").textContent = "error: "+r.error; return; }
  AB = r; const ticked = new Set(r.games);
  // games that have saves, plus any ticked game that isn't installed right now
  const withSaves = GAMES.filter(g => g.saves && g.saves.length).map(g => g.id);
  const ids = [...new Set([...withSaves, ...r.games])];
  $("abGames").innerHTML = ids.map(id => `<label class="abg"><input type="checkbox" value="${H(id)}" ${ticked.has(id) ? "checked" : ""}> ${H(gameTitle(id))} <span class="muted">${H(id)}</span></label>`).join("")
    || "<div class='muted'>No games with saves yet.</div>";
  $("abKeep").value = r.keep;
  showAutoBackup(r);
}
function showAutoBackup(r){
  const s = r.status;
  $("abState").textContent = r.games.length ? `· ${r.games.length} game${r.games.length==1?"":"s"} · ${r.watching ? (r.console_up ? "PS4 online" : "waiting for the PS4") : ""}` : "· off";
  $("abRunBtn").disabled = s.running;
  $("abLog").textContent = s.running ? "backing up… " + (s.results || []).map(x => `${x.id}/${x.user} ${x.ok ? "✓" : "✗ " + x.error}`).join(", ")
    : s.last_run ? `last run ${when(s.last_run)}: ${s.last_result}` + ((s.results || []).filter(x => !x.ok).map(x => `\n${x.id} (${x.user}): ${x.error}`).join(""))
    : "no automatic backup yet";
  clearTimeout(AB_TIMER);
  if(s.running) AB_TIMER = setTimeout(async () => { const r2 = await api("/api/autobackup"); if(r2.ok){ AB = r2; showAutoBackup(r2); if(!r2.status.running) loadAllBackups(); } }, 1500);
}
async function saveAutoBackup(){
  const games = [...document.querySelectorAll("#abGames input:checked")].map(i => i.value);
  const r = await postJSON("/api/autobackup", {games, keep: $("abKeep").value});
  if(!r.ok){ $("abLog").textContent = "error: "+r.error; return; }
  $("abLog").textContent = games.length ? `saved: ${games.length} game${games.length==1?"":"s"}, keeping ${r.keep} backups each` : "automatic backups are off";
  loadAutoBackup();
}
async function runAutoBackup(){
  await saveAutoBackup();
  const r = await postJSON("/api/autobackup/run", {});
  if(!r.ok){ $("abLog").textContent = "error: "+r.error; return; }
  loadAutoBackup();
}

// ============================================================ CAPTURES
let CAPS = [], CAP_SHOW = 60, CAPS_TARGET = null;
window.view_captures = () => { if(CAPS_TARGET !== consoleKey()) loadCaptures(); };
function gameTitle(id){ const g = GAMES.find(x => x.id === id); return g && g.title ? g.title : id || "system"; }
async function loadCaptures(){
  $("capStatus").textContent = "reading the capture folder…"; $("capGrid").innerHTML = "";
  await gamesIfEmpty();
  const where = consoleKey(), r = await api("/api/media?target="+TARGET);
  if(where !== consoleKey()) return;               // switched console meanwhile
  if(!r.ok){ $("capStatus").textContent = "error: "+r.error; return; }
  CAPS = r.items; CAPS_TARGET = where; CAP_SHOW = 60;
  const ids = [...new Set(CAPS.map(c => c.title_id))];
  $("capGame").innerHTML = "<option value=''>all games</option>" +
    ids.map(id => `<option value="${H(id)}">${H(gameTitle(id))} (${CAPS.filter(c => c.title_id === id).length})</option>`).join("");
  $("capStatus").textContent = r.truncated ? "showing the newest 3000" : "";
  renderCaptures();
}
function renderCaptures(){
  const g = $("capGame").value, k = $("capKind").value;
  const list = CAPS.filter(c => (!g || c.title_id === g) && (!k || c.kind === k));
  const photos = list.filter(c => c.kind === "photo").length;
  $("capCount").textContent = `· ${photos} photo${photos==1?"":"s"}, ${list.length - photos} video${list.length-photos==1?"":"s"} · ${SZ(list.reduce((s, c) => s + c.size, 0))}`;
  $("capGrid").innerHTML = list.slice(0, CAP_SHOW).map((c, i) => `
    <div class="cap" data-i="${CAPS.indexOf(c)}" onclick="openCapture(+this.dataset.i)">
      <div class="${c.kind === "video" ? "vid" : ""}"><img loading="lazy" alt="" src="/api/media/thumb?target=${TARGET}&path=${encodeURIComponent(c.thumb)}" onerror="this.style.visibility='hidden'"></div>
      <div class="ci"><span>${H(gameTitle(c.title_id))}</span><span class="muted">${H(c.time.slice(0, 16) || SZ(c.size))}</span></div>
    </div>`).join("") || "<div class='muted'>No captures yet. Press SHARE on the controller to take one.</div>";
  $("capMore").classList.toggle("hidden", list.length <= CAP_SHOW);
}
function openCapture(i){
  const c = CAPS[i]; if(!c) return;
  const src = `/api/ftp/download?target=${TARGET}&inline=1&path=${encodeURIComponent(c.path)}`;
  $("lbMedia").innerHTML = c.kind === "video"
    ? `<video controls autoplay src="${H(src)}"></video>` : `<img alt="" src="${H(src)}">`;
  $("lbInfo").textContent = `${gameTitle(c.title_id)} · ${c.time || c.name} · ${SZ(c.size)}`;
  $("lbDownload").href = `/api/ftp/download?target=${TARGET}&path=${encodeURIComponent(c.path)}`;
  $("lightbox").classList.remove("hidden");
}
function closeLightbox(){ $("lightbox").classList.add("hidden"); $("lbMedia").innerHTML = ""; }
document.addEventListener("keydown", e => { if(e.key === "Escape" && !$("lightbox").classList.contains("hidden")) closeLightbox(); });

// ============================================================ TOOLS
let TOOLS = [], TOOLS_TARGET = null, TOOL_PICK = null;
const TOOL_LABEL = {payload:"payload", app:"app (.pkg)", web:"web tool", pc:"PC tool"};
window.view_tools = () => loadTools();
async function loadTools(){
  const r = await api("/api/tools?target="+TARGET);
  if(!r.ok){ $("toolRows").innerHTML = "<tr><td colspan=4>error: "+H(r.error)+"</td></tr>"; return; }
  TOOLS = r.tools; TOOLS_TARGET = TARGET; renderTools();
}
function renderTools(){
  if(TOOLS_TARGET !== TARGET){ loadTools(); return; }
  const q = $("toolFilter").value.trim().toLowerCase(), ty = $("toolType").value;
  const list = TOOLS.map((t, i) => ({...t, i}))
    .filter(t => (!ty || t.type === ty) && (!q || (t.name+" "+t.desc).toLowerCase().includes(q)));
  $("toolsCount").textContent = "· " + TARGET.toUpperCase() + " · " + list.length + " of " + TOOLS.length;
  $("toolRows").innerHTML = list.map(t => `<tr>
      <td>${t.url ? `<a href="${H(t.url)}" target="_blank" rel="noopener noreferrer">${H(t.name)}</a>` : H(t.name)}${t.custom ? " <span class='badge'>yours</span>" : ""}</td>
      <td><span class="badge">${TOOL_LABEL[t.type] || H(t.type)}</span></td>
      <td>${H(t.desc)}</td>
      <td style="white-space:nowrap">
        ${t.url ? `<a class="ghost mini btnlink" href="${H(t.url)}" target="_blank" rel="noopener noreferrer">${t.url.includes("github.com/search") ? "Find" : "Get"}</a>` : ""}
        ${t.type === "payload" ? `<button class="act mini" onclick="toolAddFile(${t.i})">Add file</button>` : ""}
        ${t.type === "app" ? `<button class="ghost mini" onclick="document.querySelector('[data-view=packages]').click()">Install…</button>` : ""}
        ${t.custom ? `<button class="ghost danger mini" onclick="delTool(${A(t.id)})">✕</button>` : ""}
      </td></tr>`).join("") || "<tr><td colspan=4 class='muted'>no matches</td></tr>";
}
function toolAddFile(i){ TOOL_PICK = TOOLS[i]; $("toolFile").value = ""; $("toolFile").click(); }
async function toolFilePicked(){
  const f = $("toolFile").files[0]; if(!f || !TOOL_PICK) return;
  const fd = new FormData(); fd.append("file", f);
  $("toolLog").textContent = "adding "+f.name+"…";
  const r = await api("/api/payloads/add", {method:"POST", body:fd});
  $("toolLog").textContent = r.ok ? `${TOOL_PICK.name}: ${f.name} added to Payload sender favourites.` : "error: "+r.error;
}
async function addTool(){
  const body = {target:TARGET, name:$("ntName").value, type:$("ntType").value, url:$("ntUrl").value, desc:$("ntDesc").value};
  const r = await postJSON("/api/tools/add", body);
  if(!r.ok){ alert("error: "+r.error); return; }
  ["ntName","ntUrl","ntDesc"].forEach(id => $(id).value = "");
  loadTools();
}
async function delTool(id){ if(!confirm("Remove this tool from the list?")) return; await postJSON("/api/tools/delete", {id}); loadTools(); }

// ============================================================ STORAGE
let STORAGE_CTRL = null;
async function scanStorage(){
  if(STORAGE_CTRL){ STORAGE_CTRL.abort(); return; }
  const ctrl = new AbortController(); STORAGE_CTRL = ctrl;
  $("storageBtn").textContent = "Stop"; $("storageOut").innerHTML = ""; $("storageStatus").textContent = "scanning…";
  if(!GAMES.length) await fetchGamesQuiet();   // titles for app IDs
  try{
    await streamJSON("/api/storage?target="+TARGET, {signal:ctrl.signal}, m => {
      if(m.step) $("storageStatus").textContent = "scanning "+m.step+"…";
      else if(m.section){ const s = m.section, max = Math.max(1, ...s.items.map(i => i.bytes));
        const label = i => s.key === "apps" ? ((GAMES.find(g => g.id === i.name)||{}).title || i.name) : i.name;
        $("storageOut").insertAdjacentHTML("beforeend", `<div class="stsec"><h3><span>${H(s.label)}</span><span class="muted">${SZ(s.bytes)}</span></h3>`
          + (s.items.map(i => `<div class="strow"><span class="n" title="${H(i.name)}">${H(label(i))}${i.partial ? " <span class='badge warn'>partial</span>" : ""}</span>
              <div class="bar"><div style="width:${(i.bytes/max*100).toFixed(1)}%"></div></div><span class="v">${SZ(i.bytes)}</span></div>`).join("")
             || "<div class='muted'>nothing here</div>") + "</div>"); }
      else if(m.done) $("storageStatus").textContent = m.done.ok ? "done" : "error: "+m.done.error;
    });
  }catch(e){ $("storageStatus").textContent = e.name === "AbortError" ? "stopped" : "error: "+e; }
  finally{ STORAGE_CTRL = null; $("storageBtn").textContent = "Scan"; }
}

// ============================================================ ACTIVITY + NOTIFICATIONS
window.view_activity = () => loadActivity();
async function loadActivity(){
  const k = $("actKind").value;
  const r = await api("/api/activity"+(k ? "?kind="+k : ""));
  $("actRows").innerHTML = (r.items||[]).map(i => `<tr><td style="white-space:nowrap">${H(when(i.t))}</td><td><span class="badge ${i.ok?"":"bad"}">${H(i.kind)}</span></td>
      <td>${H(i.text)}${i.error ? " <span class='muted'>("+H(i.error)+")</span>" : ""}</td>
      <td>${i.kind==="notify" ? `<button class="ghost mini" data-m="${H(i.text)}" onclick="sendNotify(this.dataset.m)">Resend</button>` : ""}</td></tr>`).join("")
    || "<tr><td colspan=4 class='muted'>nothing yet</td></tr>";
}
async function clearActivity(){ if(!confirm("Clear the whole activity log?")) return; await postJSON("/api/activity/clear"); loadActivity(); }
async function loadNotifyLog(){
  const r = await api("/api/activity?kind=notify");
  $("notifyRows").innerHTML = (r.items||[]).slice(0, 15).map(i => `<tr><td style="white-space:nowrap">${H(when(i.t))}</td>
      <td>${H(i.text)}${i.ok ? "" : " <span class='badge bad'>failed</span>"}</td>
      <td><button class="ghost mini" data-m="${H(i.text)}" onclick="sendNotify(this.dataset.m)">Resend</button></td></tr>`).join("")
    || "<tr><td colspan=3 class='muted'>no notifications sent yet</td></tr>";
}
async function sendNotify(msg){
  msg = (msg ?? $("notifyText").value).trim(); if(!msg){ $("notifyText").focus(); return; }
  const r = await postJSON("/api/ps4/notify", {message:msg});
  $("dbgLog").textContent = r.ok ? "notification sent: "+msg : "error: "+r.error;
  if(r.ok && msg === $("notifyText").value.trim()) $("notifyText").value = "";
  await loadNotifyLog(); if(!$("view-activity").classList.contains("hidden")) await loadActivity();
}
$("notifyText").addEventListener("keydown", e => { if(e.key === "Enter") sendNotify(); });
// the old prompt() button now uses the card
window.notifyPrompt = () => { $("notifyText").scrollIntoView({behavior:"smooth", block:"center"}); $("notifyText").focus(); };
window.view_debug = () => { loadNotifyLog(); cfLoad(); };

// ============================================================ HEX VIEW UPGRADES
let LAST_BYTES = null, LAST_ADDR = null, CUR_BYTES = null, CUR_ADDR = null, MEM_TIMER = null;
function b64bytes(s){ const bin = atob(s), u = new Uint8Array(bin.length); for(let i = 0; i < bin.length; i++) u[i] = bin.charCodeAt(i); return u; }
function renderMemHex(r){
  if(!r.b64){ $("memOut").textContent = r.hex; return; }
  const bytes = b64bytes(r.b64), base = BigInt(r.addr);
  const prev = (LAST_ADDR === r.addr && LAST_BYTES && $("memDiff").checked) ? LAST_BYTES : null;
  let out = "";
  for(let i = 0; i < bytes.length; i += 16){
    let hx = "", asc = "";
    for(let j = 0; j < 16; j++){
      if(i+j >= bytes.length){ hx += "   "; continue; }
      const b = bytes[i+j], h = b.toString(16).toUpperCase().padStart(2, "0"), ch = b >= 32 && b < 127 ? String.fromCharCode(b) : ".";
      const chg = prev && i+j < prev.length && prev[i+j] !== b;
      hx += `<span class="hb${chg ? " hx-chg" : ""}" data-o="${i+j}">${h}</span> `;
      asc += chg ? `<span class="hx-chg">${H(ch)}</span>` : H(ch);
    }
    out += (base + BigInt(i)).toString(16).toUpperCase().padStart(16, "0") + "  " + hx + " " + asc + "\n";
  }
  $("memOut").innerHTML = out;
  LAST_BYTES = bytes; LAST_ADDR = r.addr; CUR_BYTES = bytes; CUR_ADDR = r.addr;
}
function memGoto(){
  const v = $("memGoto").value.trim(); if(!v) return;
  const m = v.match(/^([+-])?\s*(0x[0-9a-f]+|\d+)$/i);
  if(!m){ $("memOut").textContent = "error: offset like +0x100, -32 or 0x23ACC100"; return; }
  let a;
  if(m[1]){ if(!$("memAddr").value){ $("memOut").textContent = "error: read something first"; return; }
    a = BigInt($("memAddr").value) + (m[1] === "-" ? -1n : 1n) * BigInt(m[2]); }
  else a = MEMREG && !$("memGoto").value.toLowerCase().startsWith("0x") ? BigInt(MEMREG.start) + BigInt(m[2]) : BigInt(m[2]);
  if(a < 0n) a = 0n;
  $("memAddr").value = "0x" + a.toString(16).toUpperCase(); readMem();
}
$("memGoto").addEventListener("keydown", e => { if(e.key === "Enter") memGoto(); });
function memAutoToggle(){
  clearInterval(MEM_TIMER); MEM_TIMER = null;
  if($("memAuto").checked) MEM_TIMER = setInterval(() => {
    if($("view-debug").classList.contains("hidden")){ $("memAuto").checked = false; memAutoToggle(); return; }
    if(!$("memReadBtn").disabled && $("memAddr").value) readMem();
  }, 1000);
}
function memCopy(kind){
  if(!CUR_BYTES){ $("memOut").textContent = "read something first"; return; }
  const hx = Array.from(CUR_BYTES, b => b.toString(16).toUpperCase().padStart(2, "0"));
  let text;
  if(kind === "hex") text = hx.join(" ");
  else if(kind === "c") text = `// ${CUR_ADDR}, ${CUR_BYTES.length} bytes\nunsigned char data[${CUR_BYTES.length}] = {\n` + hx.map(h => "0x"+h).join(", ").replace(/((?:0x..,\s){16})/g, "$1\n") + "\n};";
  else text = `# ${CUR_ADDR}, ${CUR_BYTES.length} bytes\ndata = bytes.fromhex("${hx.join("")}")`;
  const say = t => { $("memCopyMsg").textContent = t; clearTimeout(memCopy.t); memCopy.t = setTimeout(() => $("memCopyMsg").textContent = "", 3000); };
  return navigator.clipboard.writeText(text).then(() => say("copied "+CUR_BYTES.length+" bytes"),
    () => { say("clipboard blocked, select and copy from the box"); $("memOut").textContent = text; });
}

// ============================================================ MEMORY SEARCH
let SCAN = null, SCAN_CTRL = null, SCAN_OFF = 0;
const scanBusy = on => { $("scanFirstBtn").disabled = on; $("scanNextBtn").disabled = on || !SCAN; $("scanStopBtn").disabled = !on;
  $("scanRefreshBtn").disabled = on || !SCAN; $("scanBarWrap").classList.toggle("hidden", !on); };
// "use PID" in the process list also fills the scan PID
const _usePid = window.usePid;
window.usePid = pid => { _usePid(pid); $("scanPid").value = pid; };
async function runScan(url, body, label){
  if(SCAN_CTRL) return;                       // one scan at a time
  const ctrl = new AbortController(); SCAN_CTRL = ctrl; scanBusy(true); $("scanBar").style.width = "0%";
  $("scanStatus").textContent = label;
  try{
    await streamJSON(url, {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(body), signal:ctrl.signal}, m => {
      if(m.progress){ const p = m.progress, pct = p.done/p.total*100; $("scanBar").style.width = pct.toFixed(1)+"%";
        $("scanStatus").textContent = p.hits != null ? `scanning ${p.region}… ${SZ(p.done)} of ${SZ(p.total)} · ${p.hits.toLocaleString()} found · ${p.secs}s`
                                                    : `checking ${p.done.toLocaleString()} of ${p.total.toLocaleString()} addresses · ${p.secs}s`; }
      else if(m.done){ const d = m.done;
        if(!d.ok){ $("scanStatus").textContent = "error: "+d.error; return; }
        SCAN = d; SCAN_OFF = 0;
        $("scanStatus").textContent = `scan ${d.round}: ${d.count.toLocaleString()} result${d.count==1?"":"s"}`
          + (d.before != null ? ` (was ${d.before.toLocaleString()})` : ` in ${SZ(d.scanned)}`) + ` · ${d.secs}s`
          + (d.truncated ? " · stopped at 2,000,000 hits, narrow it down" : "")
          + (d.count > 1 ? " · change the value in game, then Next scan" : d.count === 1 ? " · found it!" : "");
        renderScan(d); }
    });
  }catch(e){ $("scanStatus").textContent = e.name === "AbortError" ? "stopped" : "error: "+e; }
  finally{ SCAN_CTRL = null; scanBusy(false); }
}
function scanFirst(){
  if(SCAN_CTRL) return;
  const pid = $("scanPid").value.trim() || $("memPid").value.trim();
  if(!/^\d+$/.test(pid)){ $("scanStatus").textContent = "enter a PID (Process list → use PID)"; return; }
  if(!$("scanValue").value.trim()){ $("scanValue").focus(); return; }
  $("scanPid").value = pid; $("scanRows").innerHTML = ""; SCAN = null;
  return runScan("/api/ps4/scan/start", {pid, type:$("scanType").value, value:$("scanValue").value, regions:$("scanRegions").value}, "starting scan…");
}
function scanNext(){
  if(!SCAN) return;
  const mode = $("scanMode").value;
  if(mode === "exact" && !$("scanValue").value.trim()){ $("scanValue").focus(); return; }
  return runScan("/api/ps4/scan/next", {id:SCAN.id, mode, value:$("scanValue").value}, "narrowing down…");
}
function scanStop(){ if(SCAN_CTRL) SCAN_CTRL.abort(); }
function renderScan(d){
  $("scanRows").innerHTML = d.results.map(x => `<tr><td class="mono">${x.addr}</td><td class="mono">${H(x.value)}</td>
      <td><button class="ghost mini" onclick="viewAddr('${x.addr}')">View</button></td></tr>`).join("")
    || "<tr><td colspan=3 class='muted'>no results</td></tr>";
  const n = d.count; $("scanPageInfo").textContent = n ? `${d.offset+1}–${Math.min(d.offset+200, n)} of ${n.toLocaleString()}` : "";
}
async function scanPage(dir){
  if(!SCAN) return; const off = Math.max(0, SCAN_OFF + dir*200); if(off >= SCAN.count) return;
  const r = await api(`/api/ps4/scan/results?id=${SCAN.id}&offset=${off}`);
  if(r.ok){ SCAN_OFF = off; renderScan(r); } else $("scanStatus").textContent = "error: "+r.error;
}
async function scanRefresh(){
  if(!SCAN) return; $("scanRefreshBtn").disabled = true;
  let r; try{ r = await postJSON("/api/ps4/scan/refresh", {id:SCAN.id, offset:SCAN_OFF}); }
  finally{ $("scanRefreshBtn").disabled = false; }
  if(!r.ok){ $("scanStatus").textContent = "error: "+r.error; return; }
  renderScan({...SCAN, offset:SCAN_OFF, results:r.values.map(v => ({addr:v.addr, value:v.value ?? "(unreadable)"}))});
}
function viewAddr(a){
  $("memPid").value = $("scanPid").value; $("memLen").value = "64";
  const addr = BigInt(a), start = addr - (addr % 16n);
  $("memAddr").value = "0x" + start.toString(16).toUpperCase();
  $("memPid").closest(".card").scrollIntoView({behavior:"smooth", block:"start"}); readMem();
}
$("scanValue").addEventListener("keydown", e => {
  if(e.key === "Enter" && !SCAN_CTRL){ SCAN ? scanNext() : scanFirst(); }   // ignore Enter while a scan runs
});

// ============================================================ MEMORY EDITOR
// Write with the server's safety checks; asks before touching system processes or code.
// writes stay locked until the warning is acknowledged (remembered in this browser)
function editAcked(){ return $("editAck").checked; }
function applyEditLock(){
  const ok = editAcked();
  $("editWarn").classList.toggle("ack", ok);
  document.querySelectorAll(".editrow, #cheatRows").forEach(el => el.classList.toggle("locked", !ok));
}
try{ $("editAck").checked = localStorage.getItem("memEditAck") === "1"; }catch(e){}
$("editAck").addEventListener("change", () => {
  try{ localStorage.setItem("memEditAck", $("editAck").checked ? "1" : "0"); }catch(e){}
  applyEditLock();
});
applyEditLock();

async function writeMem(body){
  if(!editAcked()){
    $("editWarn").scrollIntoView({behavior:"smooth", block:"center"});
    $("editWarn").classList.remove("ack");
    return {ok:false, error:"read the memory editor warning and tick “I understand” first"};
  }
  let r = await postJSON("/api/ps4/write", body);
  for(let i = 0; i < 2 && !r.ok && r.need_confirm; i++){
    if(!confirm(r.error+"\n\nWrite anyway?")) return {ok:false, error:"cancelled"};
    if(r.need_confirm === "system") body = {...body, allow_system:true};
    else body = {...body, allow_code:true};
    r = await postJSON("/api/ps4/write", body);
  }
  if(r.ok) loadWrites();
  return r;
}
// click a byte in the hex view -> fill the editor
$("memOut").addEventListener("click", e => {
  const s = e.target.closest(".hb"); if(!s || !CUR_ADDR) return;
  $("memOut").querySelectorAll(".hb.sel").forEach(x => x.classList.remove("sel")); s.classList.add("sel");
  const off = +s.dataset.o;
  $("edAddr").value = "0x" + (BigInt(CUR_ADDR) + BigInt(off)).toString(16).toUpperCase();
  const t = $("edType").value;
  if(t === "hex") $("edValue").value = s.textContent;
  else if(CUR_BYTES){
    const n = {u8:1, i16:2, i32:4, u32:4, i64:8, f32:4, f64:8}[t];
    if(n && off + n <= CUR_BYTES.length){
      const dv = new DataView(CUR_BYTES.buffer, CUR_BYTES.byteOffset + off, n);
      const rd = {u8:()=>dv.getUint8(0), i16:()=>dv.getInt16(0,true), i32:()=>dv.getInt32(0,true), u32:()=>dv.getUint32(0,true),
                  i64:()=>dv.getBigInt64(0,true), f32:()=>+dv.getFloat32(0,true).toPrecision(7), f64:()=>dv.getFloat64(0,true)};
      $("edValue").value = rd[t]().toString();
    }
  }
  $("edValue").focus(); $("edValue").select();
});
async function editWrite(){
  const pid = $("memPid").value.trim(), addr = $("edAddr").value.trim(), value = $("edValue").value;
  if(!/^\d+$/.test(pid)){ $("edMsg").textContent = "enter a PID first"; return; }
  if(!addr){ $("edMsg").textContent = "click a byte in the hex view, or type an address"; return; }
  if(!value.trim()){ $("edValue").focus(); return; }
  $("edMsg").textContent = "writing…";
  const r = await writeMem({pid, addr, type:$("edType").value, value});
  $("edMsg").textContent = r.ok ? `wrote ${r.addr}: ${r.old_value} → ${r.new_value} (verified)` : "error: "+r.error;
  if(r.ok && $("memAddr").value) await readMem();
  return r;
}
$("edValue").addEventListener("keydown", e => { if(e.key === "Enter") editWrite(); });

// scan results get Edit and Save buttons
const _renderScan = renderScan;
renderScan = function(d){
  _renderScan(d);
  [...$("scanRows").rows].forEach((tr, i) => {
    const x = d.results[i]; if(!x) return;
    tr.cells[2].insertAdjacentHTML("beforeend", ` <button class="ghost mini" data-a="${x.addr}" onclick="editScanHit(this.dataset.a)">Edit</button>
      <button class="ghost mini" data-a="${x.addr}" onclick="saveScanHit(this.dataset.a)">☆ Save</button>`);
  });
};
async function editScanHit(addr, v){
  const cur = [...$("scanRows").rows].find(tr => tr.cells[0].textContent === addr)?.cells[1].textContent ?? "";
  if(v === undefined) v = prompt(`New value for ${addr} (${$("scanType").selectedOptions[0].text}):`, cur);
  if(v === null || !String(v).trim()) return;
  const r = await writeMem({pid:$("scanPid").value, addr, type:SCAN?.type || $("scanType").value, value:v});
  $("scanStatus").textContent = r.ok ? `wrote ${addr}: ${r.old_value} → ${r.new_value}` : "error: "+r.error;
  if(r.ok) await scanRefresh();
  return r;
}
async function saveScanHit(addr, label){
  if(label === undefined) label = prompt("Name for this address (e.g. 'Health'):", "");
  if(label === null) return;
  const t = SCAN?.type || $("scanType").value;
  const r = await postJSON("/api/cheats/add", {pid:$("scanPid").value, addr, type:t, label,
    size: t === "string" ? new TextEncoder().encode($("scanValue").value).length || 16 : t === "hex" ? ($("scanValue").value.replace(/\s|0x/gi,"").length/2)|0 : 0});
  $("scanStatus").textContent = r.ok ? `saved "${r.item.label}" to Saved addresses` : "error: "+r.error;
  await loadCheats(true);
  return r;
}
async function addCheatFromEditor(){
  const pid = $("memPid").value.trim(), addr = $("edAddr").value.trim();
  if(!pid || !addr){ $("edMsg").textContent = "pick a PID and address first"; return; }
  const label = prompt("Name for this address:", ""); if(label === null) return;
  const t = $("edType").value;
  const r = await postJSON("/api/cheats/add", {pid, addr, type:t, label,
    size: t === "hex" ? Math.max(1, ($("edValue").value.replace(/\s/g,"").length/2)|0) : t === "string" ? 16 : 0});
  $("edMsg").textContent = r.ok ? `saved "${r.item.label}"` : "error: "+r.error;
  loadCheats(true);
}

// saved addresses: live values, set, freeze
let CHEATS = [];
const TYPE_NAMES = {i32:"4-byte int", u32:"4-byte uns.", i16:"2-byte int", u8:"1 byte", i64:"8-byte int", f32:"float", f64:"double", string:"text", hex:"hex"};
async function loadCheats(live){
  const r = await api("/api/cheats"+(live ? "?live=1" : "")); if(!r.ok) return;
  const editing = document.activeElement && $("cheatRows").contains(document.activeElement);
  const sameRows = r.items.length === CHEATS.length && r.items.every((it, i) => CHEATS[i].id === it.id);
  if(editing && sameRows){   // don't redraw under the cursor; just update the values
    r.items.forEach(it => { const c = document.querySelector(`#cheatRows tr[data-id="${it.id}"] .cur`); if(c){ c.textContent = it.current ?? "?"; c.classList.toggle("frz", !!it.frozen); } });
  } else {
    $("cheatRows").innerHTML = r.items.map(it => `<tr data-id="${it.id}">
      <td><input type="text" value="${H(it.label)}" onchange="updCheat('${it.id}',{label:this.value})"></td>
      <td><input type="text" class="cpid" value="${it.pid}" style="width:60px" title="the PID changes every time the game starts" onchange="updCheat('${it.id}',{pid:this.value})"></td>
      <td class="mono">${H(it.addr)}</td><td>${TYPE_NAMES[it.type] || it.type}</td>
      <td class="mono cur ${it.frozen ? "frz" : ""}">${H(it.current ?? "")}</td>
      <td style="white-space:nowrap"><input type="text" class="setv" value="${H(it.value || "")}" placeholder="value"> <button class="act mini" onclick="setCheat('${it.id}',this)">Set</button></td>
      <td><input type="checkbox" class="frzbox" ${it.frozen ? "checked" : ""} onchange="freezeCheat('${it.id}',this)"></td>
      <td style="white-space:nowrap">${it.pointer ? `<button class="ghost mini" title="${H(ptrText(it.pointer))}: follow this path in the PID on the left" onclick="refindCheat('${it.id}',this)">↻ Re-find</button> ` : ""}<button class="ghost mini" onclick="viewCheat('${it.id}')">View</button>
        <button class="ghost danger mini" onclick="delCheat('${it.id}')">✕</button></td></tr>`).join("")
      || "<tr><td colspan=8 class='muted'>nothing saved yet. Use ☆ Save on a search result or in the editor.</td></tr>";
  }
  CHEATS = r.items;
  const fz = r.freeze || {}, errs = Object.values(fz.errors || {});
  $("cheatMsg").textContent = (fz.active ? `${fz.active} frozen · ${fz.writes.toLocaleString()} writes` : "")
    + (errs.length ? " · "+errs[0] : "") + (r.live_error ? " · can't read values: "+r.live_error : "");
}
async function updCheat(id, ch){ const r = await postJSON("/api/cheats/update", {id, ...ch}); if(!r.ok) alert("error: "+r.error); else if(r.message) alert(r.message); loadCheats(true); }
async function setCheat(id, btn, v){
  const it = CHEATS.find(c => c.id === id), tr = btn.closest("tr");
  v = v ?? tr.querySelector(".setv").value; if(!String(v).trim()) return;
  const r = await writeMem({pid:tr.querySelector(".cpid").value, addr:it.addr, type:it.type, value:v});
  $("cheatMsg").textContent = r.ok ? `${it.label}: ${r.old_value} → ${r.new_value}` : "error: "+r.error;
  if(it.frozen && r.ok) await postJSON("/api/cheats/update", {id, frozen:true, value:v});
  await loadCheats(true);
  return r;
}
async function freezeCheat(id, box){
  const tr = box.closest("tr"), v = tr.querySelector(".setv").value.trim() || tr.querySelector(".cur").textContent.trim();
  if(box.checked && !v){ box.checked = false; $("cheatMsg").textContent = "type a value to freeze at"; return; }
  if(box.checked){
    // the first write goes through the safety checks; the freezer then keeps it there
    const it = CHEATS.find(c => c.id === id);
    const w = await writeMem({pid:tr.querySelector(".cpid").value, addr:it.addr, type:it.type, value:v});
    if(!w.ok){ box.checked = false; $("cheatMsg").textContent = "error: "+w.error; return; }
  }
  const r = await postJSON("/api/cheats/update", {id, frozen:box.checked, value:v});
  if(!r.ok){ box.checked = !box.checked; $("cheatMsg").textContent = "error: "+r.error; }
  await loadCheats(true);
}
async function delCheat(id, ask = true){ if(ask && !confirm("Remove this saved address?")) return; await postJSON("/api/cheats/delete", {id}); await loadCheats(true); }
function viewCheat(id){
  const it = CHEATS.find(c => c.id === id); if(!it) return;
  $("scanPid").value = it.pid; viewAddr(it.addr); $("edAddr").value = it.addr; $("edType").value = it.type;
}
async function loadWrites(){
  const r = await api("/api/ps4/writes"); if(!r.ok) return;
  $("writeRows").innerHTML = r.items.slice(0, 30).map(w => `<tr><td style="white-space:nowrap">${H(when(w.t))}</td>
      <td>${H(w.process)} <span class="muted">PID ${w.pid}</span></td><td class="mono">${H(w.addr)}</td>
      <td class="mono">${H(w.old_value)} → ${H(w.new_value)}</td>
      <td>${w.undone ? "<span class='badge'>undone</span>" : `<button class="ghost mini" onclick="undoWrite('${w.id}')">Undo</button>`}</td></tr>`).join("")
    || "<tr><td colspan=5 class='muted'>no writes yet</td></tr>";
}
async function undoWrite(id){
  const r = await postJSON("/api/ps4/undo", {id}); if(!r.ok) alert("error: "+r.error);
  await loadWrites(); if($("memAddr").value) await readMem(); loadCheats(true);
  return r;
}
const _viewDebug = window.view_debug;
window.view_debug = () => { _viewDebug(); loadCheats(true); loadWrites(); };
setInterval(() => { if(!$("view-debug").classList.contains("hidden") && CHEATS.length) loadCheats(true); }, 1000);
