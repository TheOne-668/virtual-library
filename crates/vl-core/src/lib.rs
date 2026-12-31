pub mod config;
pub mod cover_art;
pub mod error;
pub mod playback_ticket;
pub mod security;
pub mod space;
pub mod vault;

pub use config::{AppConfig, SCHEMA_VERSION, VERSION};
pub use error::{VlError, VlResult};
pub use playback_ticket::{
    sign_playback_ticket, verify_playback_ticket, PlaybackTicketClaims, DEFAULT_TICKET_TTL_SECS,
    TICKET_PREFIX,
};
pub use space::{strip_space_prefix, PrefixMatch, SpaceScope};
