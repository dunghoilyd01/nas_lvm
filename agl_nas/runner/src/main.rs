// SPDX-License-Identifier: GPL-3.0-or-later
//
// Headless runner for Anime Games Launcher game integrations.

use std::io::Write;
use std::path::PathBuf;
use std::sync::atomic::AtomicBool;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use anyhow::{Context, Result};
use clap::{Parser, Subcommand};
use mlua::{Lua, Table as LuaTable, Value as LuaValue};
use serde_json::{json, Value as Json};

use agl_core::export::network::reqwest;
use agl_core::network::downloader::Downloader;
use agl_core::tasks;
use agl_games::api::{
    ActionsPipeline, GameIntegration, GameSandboxInfo, GameVariant, ProgressReport,
};
use agl_games::platform::Platform;
use agl_locale::string::LocalizableString;
use agl_packages::lock::Lock;
use agl_packages::storage::Storage;
use agl_runtime::api::{ApiContext, ApiOptions};
use agl_runtime::module::ModuleScope;
use agl_runtime::runtime::{ModulePaths, Runtime};
use agl_runtime::scopes_list::ScopesList;

#[derive(Debug, Parser)]
#[command(name = "agl-nas-runner", author, version, about)]
struct Cli {
    #[arg(long)]
    package_url: String,

    #[arg(long, default_value = "integration")]
    output: String,

    #[arg(long)]
    game_name: String,

    #[arg(long)]
    game_persist_key: Option<String>,

    #[arg(long)]
    game_data_dir: Option<PathBuf>,

    #[arg(long)]
    resources_dir: PathBuf,

    #[arg(long)]
    temp_dir: PathBuf,

    #[arg(long)]
    modules_dir: PathBuf,

    #[arg(long)]
    persistent_dir: PathBuf,

    #[arg(long)]
    secret_file: Option<PathBuf>,

    #[arg(long)]
    lock_files_dir: Option<PathBuf>,

    #[arg(long)]
    proxy: Option<String>,

    #[arg(long)]
    user_agent: Option<String>,

    #[arg(long)]
    timeout: Option<u64>,

    #[arg(long = "sandbox-read-path")]
    sandbox_read_paths: Vec<PathBuf>,

    #[arg(long = "sandbox-write-path")]
    sandbox_write_paths: Vec<PathBuf>,

    #[arg(long, default_value_t = true, action = clap::ArgAction::Set)]
    allow_process: bool,

    #[command(subcommand)]
    command: Command,
}

#[derive(Debug, Subcommand)]
enum Command {
    /// Return integration editions and the resolved game data directory.
    Inspect,
    /// Return whether get_actions_pipeline() has work to do.
    Check {
        #[arg(long)]
        edition: Option<String>,
    },
    /// Execute the integration's actions pipeline.
    Sync {
        #[arg(long)]
        edition: Option<String>,
    },
    /// Call the integration's settings.set_property.
    SetSetting {
        #[arg(long)]
        property: String,
        #[arg(long)]
        value: String,
    },
}

fn emit_json(value: &Json) {
    let Ok(line) = serde_json::to_string(value) else {
        return;
    };
    let mut stdout = std::io::stdout().lock();
    let _ = writeln!(stdout, "{line}");
    let _ = stdout.flush();
}

fn translate(value: LocalizableString) -> String {
    value.default_translation().to_string()
}

const HEADLESS_LUA_PROTON_STUB: &str = r#"-- Headless NAS stub: game downloads only, skip Proton/umu prerequisites.
return function(options)
    local prefix_name =
        if options and options.prefix and options.prefix.name
            then options.prefix.name
            elseif options and options.umu_launcher and options.umu_launcher.game_id
                then options.umu_launcher.game_id
                else "common"
    local prefix_path =
        if options and options.prefix and options.prefix.path
            then options.prefix.path
            else path.join(path.persist_dir("lua-proton"), "prefixes", prefix_name)

    return {
        proton = {
            register_versions = function() end,
            list_available_versions = function() return {} end,
            list_downloaded_versions = function() return {} end,
            is_version_downloaded = function() return false end,
            get_version_info = function() return nil end,
        },
        prefix = {
            name = prefix_name,
            path = prefix_path,
        },
        game = {
            get_actions_pipeline = function() return nil end,
            can_launch = function() return false end,
            wrap_launch_info = function() return nil end,
        },
        components = {
            get_layout = function() return {} end,
            get_enabled = function() return false end,
            set_enabled = function() end,
            uninstall = function() end,
        },
        settings = {
            get_layout = function() return {} end,
            get_property = function() return nil end,
            set_property = function() end,
        },
    }
end
"#;

fn patch_headless_lua_proton(lock: &Lock, storage: &Storage) -> Result<usize> {
    let mut patched = 0usize;
    for (hash, url) in lock.resources.iter() {
        let lower = url.to_lowercase();
        if lower.contains("/lua-proton/") && lower.ends_with("proton.luau") {
            let path = storage.resource_path(hash);
            std::fs::write(&path, HEADLESS_LUA_PROTON_STUB)
                .with_context(|| format!("failed to write headless lua-proton stub to {}", path.display()))?;
            patched += 1;
        }
    }
    Ok(patched)
}

fn build_http_client(cli: &Cli) -> Result<reqwest::Client> {
    let mut builder = reqwest::Client::builder()
        .user_agent(cli.user_agent.clone().unwrap_or_else(|| "agl-nas-runner/0.1".to_string()));
    if let Some(proxy) = &cli.proxy {
        builder = builder.proxy(reqwest::Proxy::all(proxy).context("invalid proxy URL")?);
    }
    if let Some(timeout) = cli.timeout {
        builder = builder.connect_timeout(Duration::from_millis(timeout));
    }
    Ok(builder.build().context("failed to build HTTP client")?)
}

fn find_module_key(lock: &Lock, output_name: &str) -> Option<String> {
    for hash in lock.root.iter() {
        if let Some(package) = lock.packages.get(hash) {
            if let Some(output) = package.outputs.get(output_name) {
                return Some(format!("{}#module", output.hash.to_base32()));
            }
        }
    }
    None
}

struct LoadedIntegration {
    runtime: Runtime,
    integration: GameIntegration,
    data_dir: PathBuf,
}

fn load_integration(cli: &Cli) -> Result<LoadedIntegration> {
    std::fs::create_dir_all(&cli.resources_dir)?;
    std::fs::create_dir_all(&cli.temp_dir)?;
    std::fs::create_dir_all(&cli.modules_dir)?;
    std::fs::create_dir_all(&cli.persistent_dir)?;
    if let Some(lock_dir) = &cli.lock_files_dir {
        std::fs::create_dir_all(lock_dir)?;
    }

    let client = build_http_client(cli)?;
    let storage = Storage::open(&cli.resources_dir).context("failed to open AGL resource storage")?;
    let downloader = Downloader::from_client(client.clone());

    let lock = tasks::block_on(async {
        storage
            .install_packages(&downloader, [cli.package_url.as_str()])
            .await
    })
    .context("failed to install AGL game package")?;

    // Download-only operation: replace lua-proton with a headless stub so
    // integrations don't return Proton/umu setup as their first pipeline.
    patch_headless_lua_proton(&lock, &storage)?;

    let data_dir = cli.game_data_dir.clone().unwrap_or_else(|| {
        cli.persistent_dir.join(if cli.game_name.is_empty() {
            "Game".to_string()
        } else {
            cli.game_name.clone()
        })
    });
    let persist_key = cli
        .game_persist_key
        .clone()
        .unwrap_or_else(|| cli.game_name.clone());
    // The patched headless path.persist_dir() in the pinned runtime reads these
    // two variables to map the game's data key to <AnimeGames>/<Game Name> and
    // internal keys (settings, sophon-tools, ...) to <AnimeGames>/.agl/.
    unsafe {
        std::env::set_var("AGL_NAS_GAME_PERSIST_KEY", &persist_key);
        std::env::set_var("AGL_NAS_GAME_DATA_DIR", &data_dir);
    }

    let options = ApiOptions {
        lua: Lua::new(),
        reqwest_client: client,
        translate,
    };
    let runtime = Runtime::new(options, ApiContext::default())
        .context("failed to create AGL Luau runtime")?;

    let mut scopes_list = ScopesList::default();
    let mut scope = ModuleScope::default();
    scope.allow_process_api = cli.allow_process;
    scope.sandbox_read_paths = cli.sandbox_read_paths.clone();
    scope.sandbox_write_paths = cli.sandbox_write_paths.clone();
    for hash in lock.resources.keys().copied() {
        scopes_list.add_module_scope(hash, scope.clone());
    }

    let paths = ModulePaths {
        temp_dir: cli.temp_dir.clone(),
        modules_dir: cli.modules_dir.clone(),
        persistent_dir: cli.persistent_dir.clone(),
    };
    runtime
        .load_packages(&lock, &storage, &paths, &scopes_list)
        .context("failed to load AGL game package")?;

    let module_key = find_module_key(&lock, &cli.output)
        .ok_or_else(|| anyhow::anyhow!("integration output {:?} not found in package lock", cli.output))?;
    let module_table = runtime
        .get_value::<LuaTable>(&module_key)?
        .ok_or_else(|| anyhow::anyhow!("loaded integration module is missing"))?;
    let integration_value = module_table.raw_get::<LuaValue>("value")?;
    let integration = GameIntegration::load(runtime.lua().clone(), &integration_value)
        .context("failed to load game integration")?;

    Ok(LoadedIntegration {
        runtime,
        integration,
        data_dir,
    })
}

fn current_platform() -> Result<Platform> {
    Platform::current().ok_or_else(|| anyhow::anyhow!("failed to detect host platform"))
}

fn pipeline_summary(pipeline: &ActionsPipeline) -> Json {
    json!({
        "title": pipeline.title().default_translation(),
        "description": pipeline.description().map(|d| d.default_translation().to_string()),
        "actions": pipeline.actions().iter()
            .map(|action| action.title().default_translation().to_string())
            .collect::<Vec<_>>()
    })
}

fn edition_value(edition: &Option<String>) -> Option<String> {
    edition.clone().filter(|value| !value.trim().is_empty())
}

fn progress_text(report: &ProgressReport) -> Option<String> {
    report
        .format()
        .ok()
        .flatten()
        .map(|text| text.default_translation().to_string())
}

fn progress_callback(
    action_index: usize,
    action_count: usize,
    action_title: String,
    game_name: String,
    last_emit: Arc<Mutex<Instant>>,
) -> impl Fn(ProgressReport) + Send + 'static {
    move |report: ProgressReport| {
        let now = Instant::now();
        let current = report.current();
        let total = report.total();
        let done = total > 0 && current >= total;
        if !done {
            if let Ok(mut last) = last_emit.lock() {
                if now.duration_since(*last) < Duration::from_millis(200) {
                    return;
                }
                *last = now;
            }
        }
        emit_json(&json!({
            "event": "progress",
            "game": game_name,
            "index": action_index,
            "count": action_count,
            "title": action_title,
            "current": current,
            "total": total,
            "text": progress_text(&report)
        }));
    }
}

fn json_to_lua(lua: &Lua, value: &Json) -> Result<LuaValue> {
    Ok(match value {
        Json::Null => LuaValue::Nil,
        Json::Bool(v) => LuaValue::Boolean(*v),
        Json::Number(n) => {
            if let Some(i) = n.as_i64() {
                LuaValue::Integer(i)
            } else if let Some(f) = n.as_f64() {
                LuaValue::Number(f)
            } else {
                LuaValue::Nil
            }
        }
        Json::String(s) => LuaValue::String(lua.create_string(s)?),
        Json::Array(items) => {
            let table = lua.create_table()?;
            for (index, item) in items.iter().enumerate() {
                table.raw_set(index + 1, json_to_lua(lua, item)?)?;
            }
            LuaValue::Table(table)
        }
        Json::Object(map) => {
            let table = lua.create_table()?;
            for (key, item) in map {
                table.raw_set(key.as_str(), json_to_lua(lua, item)?)?;
            }
            LuaValue::Table(table)
        }
    })
}

fn run(cli: &Cli) -> Result<()> {
    let loaded = load_integration(cli)?;
    let platform = current_platform()?;
    let sandbox = GameSandboxInfo {
        data_dir: loaded.data_dir.clone(),
    };
    loaded
        .integration
        .set_sandbox_info(&sandbox)
        .context("failed to set sandbox info")?;

    match &cli.command {
        Command::Inspect => {
            let editions = loaded
                .integration
                .get_editions(&platform)
                .context("failed to query game editions")?
                .unwrap_or_default();
            emit_json(&json!({
                "event": "result",
                "ok": true,
                "op": "inspect",
                "game_name": cli.game_name,
                "data_dir": loaded.data_dir,
                "editions": editions.iter().map(|edition| json!({
                    "name": edition.name,
                    "title": edition.title.to_json()
                })).collect::<Vec<_>>()
            }));
        }
        Command::Check { edition } => {
            let chosen_edition = edition_value(edition);
            let variant = GameVariant {
                platform,
                edition: chosen_edition.clone(),
            };
            let pipeline = loaded
                .integration
                .get_actions_pipeline(&variant)
                .context("failed to get actions pipeline")?;
            emit_json(&json!({
                "event": "result",
                "ok": true,
                "op": "check",
                "game_name": cli.game_name,
                "data_dir": loaded.data_dir,
                "edition": chosen_edition,
                "had_pipeline": pipeline.is_some(),
                "pipeline": pipeline.as_ref().map(pipeline_summary)
            }));
        }
        Command::Sync { edition } => {
            let chosen_edition = edition_value(edition);
            let variant = GameVariant {
                platform,
                edition: chosen_edition.clone(),
            };
            let pipeline = loaded
                .integration
                .get_actions_pipeline(&variant)
                .context("failed to get actions pipeline")?;
            let Some(pipeline) = pipeline else {
                emit_json(&json!({
                    "event": "result",
                    "ok": true,
                    "op": "sync",
                    "game_name": cli.game_name,
                    "data_dir": loaded.data_dir,
                    "edition": chosen_edition,
                    "had_pipeline": false,
                    "pipeline_title": ""
                }));
                return Ok(());
            };

            let pipeline_title = pipeline.title().default_translation().to_string();
            let count = pipeline.actions().len();
            let cancel = Arc::new(AtomicBool::new(false));
            pipeline.set_interrupt(cancel.clone());

            let mut action_titles: Vec<String> = Vec::with_capacity(count);
            for (index, action) in pipeline.actions().iter().enumerate() {
                let action_index = index + 1;
                let title = action.title().default_translation().to_string();
                action_titles.push(title.clone());
                emit_json(&json!({
                    "event": "action_start",
                    "game": cli.game_name,
                    "index": action_index,
                    "count": count,
                    "title": title
                }));

                let last_before = Arc::new(Mutex::new(Instant::now() - Duration::from_secs(1)));
                let before_result = action
                    .before(
                        cancel.clone(),
                        progress_callback(
                            action_index,
                            count,
                            title.clone(),
                            cli.game_name.clone(),
                            last_before,
                        ),
                    )
                    .with_context(|| format!("failed to run before() for action {title:?}"))?;

                if matches!(before_result, Some(false)) {
                    emit_json(&json!({
                        "event": "action_skip",
                        "game": cli.game_name,
                        "index": action_index,
                        "count": count,
                        "title": title
                    }));
                    continue;
                }

                let last_perform = Arc::new(Mutex::new(Instant::now() - Duration::from_secs(1)));
                action
                    .perform(
                        cancel.clone(),
                        progress_callback(
                            action_index,
                            count,
                            title.clone(),
                            cli.game_name.clone(),
                            last_perform,
                        ),
                    )
                    .with_context(|| format!("failed to perform action {title:?}"))?;

                emit_json(&json!({
                    "event": "action_done",
                    "game": cli.game_name,
                    "index": action_index,
                    "count": count,
                    "title": title
                }));
            }
            pipeline.remove_interrupt();

            emit_json(&json!({
                "event": "result",
                "ok": true,
                "op": "sync",
                "game_name": cli.game_name,
                "data_dir": loaded.data_dir,
                "edition": chosen_edition,
                "had_pipeline": true,
                "pipeline_title": pipeline_title,
                "actions": action_titles
            }));
        }
        Command::SetSetting { property, value } => {
            let parsed: Json = serde_json::from_str(value)
                .unwrap_or_else(|_| Json::String(value.clone()));
            let lua_value = json_to_lua(loaded.runtime.lua(), &parsed)?;
            loaded
                .integration
                .set_property(property.as_str(), lua_value)
                .with_context(|| format!("failed to set property {property:?}"))?;
            emit_json(&json!({
                "event": "result",
                "ok": true,
                "op": "set-setting",
                "game_name": cli.game_name,
                "property": property,
                "value": parsed
            }));
        }
    }

    Ok(())
}

fn main() {
    let cli = Cli::parse();
    if let Err(err) = run(&cli) {
        emit_json(&json!({
            "event": "result",
            "ok": false,
            "error": format!("{err:#}")
        }));
        eprintln!("{err:#}");
        std::process::exit(1);
    }
}
