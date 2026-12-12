# Option C — native Linux acquisition of Wuthering Waves launcher resources

Status: **plan only, nothing implemented.**
Scope: keep the JP/EN/CN/KR voice packs (and the launcher-managed resource packs) present and
current on the NTFS master, while the game itself keeps being updated by `steamcmd`.

Target tree: `/mnt/game_master/SteamLibrary/steamapps/common/Wuthering Waves`
(app `3513350`, depot `3513351`, branch `fullpackage`).

---

## 0. Verdict up front

| Tier | What | Native today? |
|---|---|---|
| **A** | Core content, `Option_Pack_*` base paks, any file listed in the public `indexFile.json` | **Yes** — plaintext JSON + `md5` + `size`, no crypto |
| **B** | `Lang_*`, `RoleVoice/*`, the `3.8.x` delta sub-dirs, `ResManifest`, `Mount` | **No** — gated behind `UKuroLauncherLibrary.Decrypt` |

So Option C is real, but it splits into two jobs:

1. a native downloader for Tier A that works **today** (≈300 LOC, stdlib only);
2. **one** instrumented launcher run (Wine or a throw-away Windows VM) to recover the
   decrypt primitive, after which Tier B is pure Linux forever.

Steady state is 100 % Linux, no game launch, no Windows — the single exception is that
one-off extraction run in Phase 2. Everything below is written around that split.

---

## 1. Evidence gathered (all verified against the live CDN / the local tree)

### 1.1 A plaintext resource index exists, per bundle

```
https://pcdownload-huoshan.aki-game.net/launcher/game/G153/50004/3.8.0/e79ed48f23f548028517adf8749ba73d/index.json
```
→ 28 061 B, keys `resourcePacks`, `bundles`. Only `common`, `sd`, `hd`, `uhd`.

Per-pack index (plain JSON, no encryption, no base64):

```
…/e79ed48f23f548028517adf8749ba73d/common/indexFile.json   42 356 741 503 B  738 entries
…/e79ed48f23f548028517adf8749ba73d/hd/indexFile.json       45 785 999 464 B  104 entries
…/e79ed48f23f548028517adf8749ba73d/sd/indexFile.json       21 286 765 082 B  104 entries
…/e79ed48f23f548028517adf8749ba73d/uhd/indexFile.json      66 955 185 573 B  104 entries
```

Entry shape:

```json
{"resource":[{"dest":"Client/Content/UHD/pakchunk102-UHD-WindowsNoEditor.sig",
              "md5":"7c373a292f0c8c12cc5f57538b6ca088","size":2948}, …],
 "tagGroups":{"min": …}}
```

Download URL = `{baseUrl}` + full `dest` (verified: HTTP 200, `Content-Length` 2948):

```
…/e79ed48f23f548028517adf8749ba73d/zip/Client/Content/UHD/pakchunk102-UHD-WindowsNoEditor.sig
```

`common` also carries the Option-pack **base** paks (26 entries), e.g.
`Client/Saved/Resources/3.8.0/Option_Pack_DianDaoTa/Base/pakchunk50-WindowsNoEditor.pak` →
Tier A already covers the Option packs.

Note `common` (42.36 GB) + `hd` (45.79 GB) = **88.15 GB**, which matches the Steam depot
`SizeOnDisk` 88 144 115 528 B. Same content, two delivery systems.

### 1.2 Language packs are absent from every plaintext index

Searched `common`, `hd`, `sd`, `uhd` and the old monolithic 3.7.1 index (719 entries):
`Lang_` 0, `RoleVoice` 0, `ResManifest` 0, `Mount` 0.
`Option_Pack_` is present (26 per bundle) — but only the `Base` files, not the `3.8.x` deltas.

### 1.3 The Steam/global entry index is encrypted

Steam/global launcher config extracted from `pakchunk0` entry 752:

```
UrlPath=zXGBurT1FHY5eBpEhgbCw7n85imvi3XR
InternalPrefix = aki-config-{aws,qcloud,akamai,huoshan}.aki-game.net (+ aki-game2.net)
```

```
GET https://aki-config-aws.aki-game.net/zXGBurT1FHY5eBpEhgbCw7n85imvi3XR/index.json
→ 200, 37 888 chars of base64 → 28 400 B ciphertext
   first 16 B  = 33a373a92263a03de5fccbe387871dfa   (constant)
   1775/1775 unique 16-B blocks, byte entropy 7.994
```

And `Client/Saved/Resources/3.8.0/ResManifest/ManifestLang_*.txt` have the same shape:
UTF-8 BOM + base64, **first 16 bytes identical across all manifests**
(`f7a7c59f106d2d71e43fade4b9f3bf76`), payload diverges at byte 16, decoded length a multiple
of 16 (en/ja/zh 5072, ko 3664, Launcher 2736, Resource 42736).

A constant first block + unique subsequent blocks means: deterministic cipher, no per-file
nonce, and a fixed 16-byte plaintext header (or a fixed IV). That is consistent with AES-ECB,
AES-CBC with a hardcoded IV, or a CTR stream with a fixed counter — but the key is **not**
recoverable from ciphertext.

### 1.4 Static key recovery: attempted, exhausted

| Attempt | Candidates | Result |
|---|---|---|
| AES-128/256 ECB + CBC(0/header IV), keys = raw/md5/sha1/sha256 of every ≥4-char string in `Client-Win64-Shipping.exe` + `Aki.Launcher.dll` | 6 052 888 | 0 |
| Same, keys = config values, `UrlPath`, product names, classic literals | 143 | 0 |
| SM4 ECB/CBC, same literals | 98 | 0 |
| AES-128 **and** AES-256, key = *every 16/32-byte window* of the 166 MB exe **and** the launcher DLL, strict 32-byte-plaintext check | ~172 M | 0 |

Conclusion: the key is derived at runtime (per build) and/or the primitive is not AES.
Static cracking is not a sane path; **Phase 2 extracts it at runtime instead** — which is
cheap once we know where to look (see below).

### 1.5 Mount files are plaintext, tiny, and content-addressed

```
Client/Saved/Resources/3.8.0/Mount/MountLang_ja.txt   (273 B)
::Mount::
Lang_ja/Base/pakchunk11-WindowsNoEditor,4,1A8FC734…1215,D1A58B32…01FE,,
Lang_ja/3.8.5/pakchunk11-WindowsNoEditor_P,9,1039492B…FEE8,D466E48C…BFF2,,
::Del::
```

Same schema for `MountResource.txt`, `MountResource_HD.txt`, `MountOption_Pack_*.txt`,
`MountLauncher.txt`. 40-hex fields are SHA1 (`Base` vs patch hash). `MountLang_*` gives the
authoritative **mount list for a language** — 1 base pak + 1 delta pak. It is written by the
launcher, not shipped in the depot, and must be regenerated whenever the pack changes.

### 1.6 Local footprint (why the tree is ~168 GB for an 88 GB depot)

| Path | Size |
|---|---|
| `Lang_ja/` (Base 3.8.x + `3.8.5` patch) | ~1.9 GB |
| `RoleVoice/` (59 × `role_lang_*_ja`) | 184 MB |
| `Option_Pack_*` + `_HD` (22 trees) | ~24 GB |
| nested standalone `Wuthering Waves Game/` | ~79 GB |
| core depot | 88 GB |

Per language ≈ **2.1 GB**. Four languages ≈ 8.4 GB on the master (clones inherit it).

`RoleVoice` is *not* in `MountLang_*`; its file list only exists in `ManifestLang_*`, so it is
strictly Tier B.

---

## 2. How the launcher does it (reference flow, from `Aki.Launcher.dll`)

```
GetMixUri() + "/" + GetPlatform() + "/config.json"
        ↓  UKuroLauncherLibrary.Decrypt
{ "ResVersions": { "launcher": …, "resource": …, "en": …, "ja": …, "zh": …, "ko": …,
                   "Option_<map>": …, "ManifestAggregated": … } }
        ↓  AppPathMisc.GetManifestRoute
{ResUri}/{platform}/{latestVersion}/{manifestName}.txt     platform = WindowsNoEditor
        ↓  DiffUpdate.LoadManifest → UKuroLauncherLibrary.Decrypt
ManifestLang_<code>_<ver>.txt   →   ResolveManifests → AnalyzeRequireFiles
        ↓  DownloadFiles
{ResUri}/{platform}/{version}/{entry.path}      entry = "Lang_ja/Base/pakchunk11-WindowsNoEditor,4,<md5>,<md5>,,"
        ↓
Client/Saved/Resources/{packageVersion}/Lang_ja/…  +  ResManifest/…  +  Mount/Mount*.txt
```

`ResPackageInfo.Init()` iterates `ResVersions` keys: `launcher`, `resource`, each language code,
`Option_*`, and `ManifestAggregated`; `BuildRoleVoiceItems()` expands `role_lang_*` into
`RoleVoices`; `VoiceResourceModule.PrepareManifests()` drives the download.

`launcherDownloadConfig.json` in this tree: `{"appId":"50019","bundles":{"SD":{"version":"3.8.0",
"resourcePacks":["common","sd"]}}}` — the Steam flavor is app 50019, bundle SD.

---

## 3. Phase 1 — Tier A native engine (works today, no crypto)

Goal: stop depending on the official launcher for anything that is already public.

1. **Discover** — `index.json` for the plaintext index (`G153/50004/<version>/<hash>/index.json`).
   Hash comes from the URL itself once known; cache `{version → hash}` in the state file and
   fall back to the last known hash.
2. **Plan** — read `<pack>/indexFile.json`, filter to the paths we care about
   (`Client/Saved/Resources/<ver>/Option_Pack_*`, `Client/Content/…`), compare against disk by
   size first, `md5` only when size matches but state says stale.
3. **Fetch** — `{baseUrl}{dest}`, resume via `.part`, verify `md5`, atomic `os.replace`.
   Reuse `nas_common.ProgressTracker` (net/disk throughput already implemented in `004e30d`).
4. **Mirrors** — `cdnList` from `index.json`, probe `K1/K2/P` ordering, stick to the first that
   answers a 1-byte range request.

Deliverable: `wuwa_extras.py --packs common,option --verify`, plus a `--dry-run` that prints
the byte plan before touching the master.

## 4. Phase 2 — recover the decrypt primitive (one-off, ~1 h of work)

Not a rewrite of the crypto — just read the answer out of a running launcher.

1. Start the official launcher under **Wine** (or a disposable Windows VM) against a copy of the
   tree, let it check for updates so it fetches and decrypts `config.json`.
2. **Memory scan, no hooking needed**: grep the process for the UTF-8 markers
   `"ResVersions"`, `"ManifestAggregated"`, `"role_lang_"`, `"Lang_ja/Base"`.
   The decrypted JSON / manifest text is sitting in the heap in plaintext.
3. Recover the key exactly: take one 16-byte ciphertext block whose plaintext we just dumped,
   then scan **all 16/32-byte windows of process memory** and keep the window that
   `AES-ECB-decrypts(ciphertext) == plaintext`. That is an exact test, no guessing.
   (If nothing matches, the primitive is not AES → then dump the `UKuroLauncherLibrary`
   code page and match against SM4/XXTEA/CTR; we will already have known
   plaintext/ciphertext pairs, so identification is mechanical.)
4. Confirm the mode (ECB vs CBC-with-header-IV vs CTR) against **all five** local manifests and
   against the 28 400-byte entry index. Commit the resulting test vectors to
   `tests/fixtures/wuwa_manifest_vectors.json` so a future key rotation fails loudly.
5. Store the result in `.env` (`NASDAQ_…` style, e.g. `WUWA_RES_KEY`, `WUWA_RES_MODE`,
   `WUWA_RES_IV`) — no key material in the repo.

Fallback if extraction is refused/blocked: run the launcher under Wine into a *staging*
`Resources/` dir per update and rsync it into the master. Still Linux-hosted, but the
"no Windows, no launcher" property is lost for updates.

## 5. Phase 3 — Tier B downloader (pure Linux after Phase 2)

- `config.json` → `ResVersions`; per desired language `ja/en/zh/ko`:
  - fetch `ManifestLang_<code>_<ver>.txt` for `{ResUri}/{platform}/{latestVersion}/…`
  - decrypt + parse `path,flag,<md5>,<md5>,,`
  - build the plan against `ResManifest/` + on-disk state, `HEAD` for sizes (manifests carry no size)
  - download `{ResUri}/{platform}/{version}/{path}` into
    `Client/Saved/Resources/<pkgver>/<path>`, verify md5, atomic move, fetch the matching `.sig`
  - `RoleVoice/role_lang_*_<lang>` is expanded from the same manifest (`BuildRoleVoiceItems`)
- regenerate `Mount/MountLang_<code>.txt` from the manifest's mountable subset (same
  `::Mount::` / `::Del::` shape the launcher writes)
- update `ResManifest/ManifestLang_<code>_<ver>.txt` names + the state file

Crypto implementation: stdlib only → shell out to `openssl enc -aes-…` (present on the NAS,
constant-time, no new Python dep) or ship a ~120-line pure-Python AES if `openssl` is
undesirable. Prefer `openssl`; it keeps the diff small.

## 6. Phase 4 — repo / policy integration

- `manage_games.py`: `--voice en,ja,zh,ko`, `--extras all|base|option`, `--verify`, `--prune`.
  WuWa becomes a first-class entry next to HoYo/Steam, with `supports_voice_packs` semantics
  borrowed from `hoyo_sophon/hoyo_nas/api.py`.
- `update_all_games.py`: new Phase 1b after the `steamcmd` update — "WuWa launcher extras"
  runs only when the depot build changed or a requested language is missing/stale.
- `refresh_clones.py`: unchanged (clones copy from master); but the master must hold the
  **union** of desired languages, because clones cannot fetch (no key on clones by design? or
  same `.env` — decision point).
- Cockpit: generalize the hardcoded HoYo voice modal in `cockpit/app.js` into an "extras" modal;
  WuWa shows 4 language checkboxes + Option packs, sized with preflight disk check.
  Progress already renders net/disk I/O in the banner and inline rows.
- Preflight: `shutil.disk_usage` — 2.2 GB per new language, ~24 GB if Option packs are missing.
- Failure policy: version mismatch or md5 mismatch ⇒ **job fails**, never silently keeps a stale
  pack; `--prune` is the only thing allowed to delete.

## 7. Master / clone / duplicate-tree decisions

1. **Authoritative tree** = `Wuthering Waves/` (Steam depot). The nested
   `Wuthering Waves Game/` (79 GB) is a standalone leftover: use its `Lang_en` as a first-install
   seed (md5-verify before adopting), then delete it → reclaims ~79 GB.
2. **Union on master**: en + ja + zh + ko (~8.4 GB) + Option packs (~24 GB), regardless of what
   any single clone plays.
3. **Add-only**: a language is added by request and then kept up to date; removal only via
   `--prune <lang>` with an explicit confirmation.
4. **Version coupling**: `Lang_*` versions (`3.8.5`, …) are independent of the pkg version
   (`3.8.0`) and of the depot build. The downloader must track both, and refuse to "fix up"
   a pack whose manifest version is older than the one recorded in `Mount/`.

## 8. Risks

| Risk | Mitigation |
|---|---|
| Key rotation per build (Kuro can re-key) | test vectors in the repo; on mismatch, fail with "re-run Phase 2" instead of writing garbage |
| Endpoint / hash churn (`UrlPath`, `G153/50004`) | everything in config, not code; plaintext Tier A degrades gracefully |
| ToS | personal archival of content the account already licenses; no redistribution, no auth bypass — only the same files the launcher would fetch |
| `openssl` missing | fallback pure-Python AES module |
| Disk pressure on NTFS master | preflight + fail-fast; Option packs can be skipped per install |
| `.sig` validation by the game | always fetch `*.sig` alongside `*.pak` from the manifest |

## 9. Effort

| Phase | Size | Blocking? |
|---|---|---|
| 1 — Tier A engine | ~300 LOC + tests | no |
| 2 — key extraction | script + one manual run | **blocks voice packs** |
| 3 — Tier B engine | ~400 LOC + tests | no |
| 4 — CLI / cockpit / docs | ~200 LOC | no |

## 10. Decision points

1. Approve the single instrumented launcher run (Wine or throw-away Windows VM) for Phase 2?
   Without it, voice packs stay copy-from-another-install forever.
2. All four languages (~8.4 GB on master), or a subset?
3. Delete the nested 79 GB `Wuthering Waves Game/` tree after seeding `Lang_en`?
4. Option packs: all 22 (incl. `_HD`, ~24 GB) or base only?
5. Keys on the master only, or also on clones (so clones could self-heal)?
