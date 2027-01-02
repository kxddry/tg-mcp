//! Both transports share one immutable catalog and the same dispatch policy.
use std::sync::Arc;

use anyhow::{Result, bail};
use base64::{Engine, engine::general_purpose::STANDARD};
use rmcp::{
    ErrorData, RoleServer, ServerHandler, ServiceExt,
    model::{
        CacheScope, CallToolRequestParams, CallToolResponse, CallToolResult, ContentBlock,
        DiscoverResult, Implementation, InitializeRequestParams, InitializeResult,
        ListResourcesResult, ListToolsResult, PaginatedRequestParams, ReadResourceRequestParams,
        ReadResourceResponse, ReadResourceResult, Resource, ResourceContents, ServerCapabilities,
        ServerConfig, SubscriptionFilter, Tool,
    },
    service::{QuitReason, RequestContext, ServerInitializeError, SubscriptionContext},
    transport::stdio_pipes,
};
use serde_json::Value;
use tokio::sync::broadcast::error::RecvError;
use tokio_util::sync::CancellationToken;

use crate::{App, Config, Output, failure};

mod http;
mod proxy;
#[cfg(test)]
mod tests;

pub use proxy::proxy;

const DISCOVERY_TTL_MS: u64 = 5 * 60 * 1000;
const HEALTH: &str = "telegram://health";
const INBOX: &str = "telegram://inbox";
const TOKEN: &str = "TELEGRAM_MCP_HTTP_TOKEN";

fn token(cfg: &Config) -> Result<&str> {
    match cfg.get(TOKEN) {
        Some(token)
            if !token.is_empty() && token.bytes().all(|b| b.is_ascii_graphic() && b != b',') =>
        {
            Ok(token)
        }
        _ => bail!("Set a valid {TOKEN} for HTTP access"),
    }
}

/// Validate credentials before the CLI opens sessions or registers a proxy.
pub fn validate_http_token(cfg: &Config) -> Result<()> {
    token(cfg).map(|_| ())
}

struct Server {
    app: App,
    info: ServerConfig,
    tools: Vec<Tool>,
    resources: Vec<Resource>,
}

impl Server {
    fn new(app: App) -> Self {
        let capabilities = ServerCapabilities::builder()
            .enable_tools()
            .enable_resources()
            .enable_resources_subscribe()
            .build();
        let info = ServerConfig::new(capabilities)
            .with_server_info(Implementation::new(
                env!("CARGO_PKG_NAME"),
                env!("CARGO_PKG_VERSION"),
            ))
            .with_instructions(app.instructions());
        let mut resources = vec![
            Resource::new(HEALTH, "telegram_health")
                .with_description("Accounts, mirror status, permissions and rate limits.")
                .with_mime_type("application/json"),
            Resource::new("telegram://changelog", "telegram_changelog")
                .with_description("Bundled release notes.")
                .with_mime_type("text/markdown"),
        ];
        if app.enabled("sql") && !app.config.restricted() {
            resources.extend([
                Resource::new("telegram://schema/brief", "telegram_columns")
                    .with_description("Mirror columns, coverage and FTS joins.")
                    .with_mime_type("application/json"),
                Resource::new("telegram://schema", "telegram_schema")
                    .with_description("SQLite schema, mirror coverage and FTS joins.")
                    .with_mime_type("application/json"),
                Resource::new(INBOX, "telegram_inbox")
                    .with_description("Unread non-archived dialogs across mirrored accounts.")
                    .with_mime_type("application/json"),
            ]);
        }
        Self {
            tools: app.tools(),
            app,
            info,
            resources,
        }
    }
}

fn tool_result(result: Result<Output>) -> CallToolResult {
    // Keep one compact JSON copy, then any inline JPEGs in manifest order.
    match result {
        Ok(output) => {
            let mut blocks = vec![ContentBlock::text(output.envelope().to_string())];
            blocks.extend(
                output
                    .images
                    .into_iter()
                    .map(|bytes| ContentBlock::image(STANDARD.encode(bytes), "image/jpeg")),
            );
            CallToolResult::success(blocks)
        }
        Err(error) => CallToolResult::error(vec![ContentBlock::text(failure(&error).to_string())]),
    }
}

impl ServerHandler for Server {
    fn get_info(&self) -> ServerConfig {
        self.info.clone()
    }

    async fn initialize(
        &self,
        request: InitializeRequestParams,
        context: RequestContext<RoleServer>,
    ) -> Result<InitializeResult, ErrorData> {
        let mut info = self.negotiate_initialize(&request)?;
        context.peer.set_peer_info(request);
        // Only the discovery lifecycle supports our subscriptions/listen streams.
        if let Some(resources) = &mut info.capabilities.resources {
            resources.subscribe = None;
        }
        Ok(info)
    }

    async fn discover(&self, _: RequestContext<RoleServer>) -> Result<DiscoverResult, ErrorData> {
        Ok(DiscoverResult::from_server_info(
            self.supported_protocol_versions().into_owned(),
            self.get_info(),
        )
        .with_ttl_ms(DISCOVERY_TTL_MS)
        .with_cache_scope(CacheScope::Private))
    }

    fn get_tool(&self, name: &str) -> Option<Tool> {
        self.tools.iter().find(|t| t.name == name).cloned()
    }

    async fn list_tools(
        &self,
        _: Option<PaginatedRequestParams>,
        _: RequestContext<RoleServer>,
    ) -> Result<ListToolsResult, ErrorData> {
        Ok(ListToolsResult::with_all_items(self.tools.clone())
            .with_ttl_ms(DISCOVERY_TTL_MS)
            .with_cache_scope(CacheScope::Private))
    }

    async fn call_tool(
        &self,
        request: CallToolRequestParams,
        context: RequestContext<RoleServer>,
    ) -> Result<CallToolResponse, ErrorData> {
        let name = request
            .name
            .strip_prefix(&self.app.config.prefix)
            .filter(|name| self.app.enabled(name))
            .ok_or_else(|| ErrorData::invalid_params("Unknown tool", None))?;
        let args = Value::Object(request.arguments.unwrap_or_default());
        let result = context
            .ct
            .run_until_cancelled(self.app.call(name, args))
            .await
            .ok_or_else(|| ErrorData::internal_error("Request cancelled", None))?;
        Ok(tool_result(result).into())
    }

    async fn list_resources(
        &self,
        _: Option<PaginatedRequestParams>,
        _: RequestContext<RoleServer>,
    ) -> Result<ListResourcesResult, ErrorData> {
        Ok(ListResourcesResult::with_all_items(self.resources.clone())
            .with_ttl_ms(DISCOVERY_TTL_MS)
            .with_cache_scope(CacheScope::Private))
    }

    async fn read_resource(
        &self,
        request: ReadResourceRequestParams,
        _: RequestContext<RoleServer>,
    ) -> Result<ReadResourceResponse, ErrorData> {
        let resource = self
            .resources
            .iter()
            .find(|r| r.uri == request.uri)
            .ok_or_else(|| ErrorData::resource_not_found("Unknown resource", None))?;
        let text = self.app.resource(&resource.uri).await.map_err(|error| {
            ErrorData::internal_error("Cannot read resource", Some(failure(&error)))
        })?;
        let content = ResourceContents::text(text, request.uri)
            .with_mime_type(resource.mime_type.as_deref().unwrap_or("text/plain"));
        Ok(ReadResourceResult::new(vec![content]).into())
    }

    fn accepted_subscription_filter(&self, _: &SubscriptionFilter) -> Option<SubscriptionFilter> {
        // rmcp intersects this list with the client's filter before acknowledging.
        let live = self
            .resources
            .iter()
            .filter(|r| matches!(r.uri.as_str(), HEALTH | INBOX));
        Some(
            SubscriptionFilter::builder()
                .resource_subscriptions(live.map(|r| &r.uri))
                .build(),
        )
    }

    async fn listen(&self, context: SubscriptionContext) -> Result<(), ErrorData> {
        let Some(uris) = &context.accepted().resource_subscriptions else {
            return Ok(());
        };
        let updates: Vec<_> = [HEALTH, INBOX]
            .into_iter()
            .filter(|uri| uris.iter().any(|s| s == uri))
            .collect();
        let mut events = self.app.events.subscribe();
        let mut inbox = self.app.inbox_updates();
        loop {
            let event = tokio::select! {
                _ = context.cancelled() => return Ok(()),
                // Changes such as a committed read marker don't produce
                // message events and only affect the inbox resource.
                changed = inbox.changed(), if updates.contains(&INBOX) => {
                    if changed.is_err() || context.sink().notify_resource_updated(INBOX).await.is_err() {
                        return Ok(());
                    }
                    continue;
                }
                event = events.recv() => event,
            };
            match event {
                Err(RecvError::Closed) => return Ok(()),
                // A lagged reader should refresh, but never signal hidden activity.
                Err(RecvError::Lagged(_)) if self.app.config.restricted() => continue,
                Ok(event) if self.app.config.restricted() => {
                    let Some(chat) = event["chat_id"].as_i64() else {
                        continue;
                    };
                    let topic = event["topic_id"]
                        .as_i64()
                        .and_then(|v| i32::try_from(v).ok());
                    if !self.app.config.allows(chat, topic) {
                        continue;
                    }
                }
                _ => {}
            }
            for &uri in &updates {
                if context.sink().notify_resource_updated(uri).await.is_err() {
                    return Ok(());
                }
            }
        }
    }
}

pub async fn serve(
    app: App,
    transport: &str,
    host: &str,
    port: u16,
    stop: CancellationToken,
) -> Result<()> {
    let server = Arc::new(Server::new(app));
    match transport {
        "stdio" => {
            let service = match server.serve_with_ct(stdio_pipes(), stop).await {
                Ok(service) => service,
                Err(
                    ServerInitializeError::Cancelled | ServerInitializeError::ConnectionClosed(_),
                ) => return Ok(()),
                Err(_) => bail!("MCP initialization failed on stdio"),
            };
            if let QuitReason::JoinError(error) = service.waiting().await? {
                return Err(error.into());
            }
        }
        "http" => {
            let router = http::router(server, stop.child_token())?;
            let listener = tokio::net::TcpListener::bind((host, port)).await?;
            axum::serve(listener, router)
                .with_graceful_shutdown(stop.cancelled_owned())
                .await?;
        }
        _ => bail!("Expected http or stdio transport"),
    }
    Ok(())
}
