use base64::engine::general_purpose::URL_SAFE_NO_PAD;
use base64::Engine;
use chrono::Utc;
use hmac::{Hmac, Mac};
use serde::{Deserialize, Serialize};
use sha2::Sha256;
use uuid::Uuid;

use crate::security::constant_time_eq;
use crate::SpaceScope;

type HmacSha256 = Hmac<Sha256>;

pub const DEFAULT_TICKET_TTL_SECS: i64 = 14_400; // 4h（契约 4~6h）
pub const TICKET_PREFIX: &str = "vlpt1.";

/// 受限播放票据载荷：严格锁死 `space + work_id + user_id + exp`。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct PlaybackTicketClaims {
    pub space: String,
    pub work_id: Uuid,
    pub user_id: Option<Uuid>,
    pub exp: i64,
}

impl PlaybackTicketClaims {
    pub fn matches_scope(&self, space: SpaceScope, work_id: Uuid) -> bool {
        self.space.eq_ignore_ascii_case(space.as_str())
            && self.work_id == work_id
            && Utc::now().timestamp() <= self.exp
    }
}

/// 签发受限 `playback_token`（格式：`vlpt1.<b64_payload>.<b64_hmac_sha256>`）。
pub fn sign_playback_ticket(
    secret: &str,
    space: SpaceScope,
    work_id: Uuid,
    user_id: Option<Uuid>,
    ttl_secs: i64,
) -> (String, i64) {
    let safe_ttl = ttl_secs.clamp(300, 21_600);
    let claims = PlaybackTicketClaims {
        space: space.as_str().to_string(),
        work_id,
        user_id,
        exp: Utc::now().timestamp() + safe_ttl,
    };
    let raw = serde_json::to_vec(&claims).unwrap_or_default();
    let payload = URL_SAFE_NO_PAD.encode(raw);
    let sig = compute_sig(secret, &payload);
    (format!("{TICKET_PREFIX}{payload}.{sig}"), safe_ttl)
}

/// 验签并解析受限 `playback_token`；过期、篡改或前缀不符一律返回 `None`。
pub fn verify_playback_ticket(secret: &str, token: &str) -> Option<PlaybackTicketClaims> {
    if secret.is_empty() {
        return None;
    }
    let rest = token.strip_prefix(TICKET_PREFIX)?;
    let (payload, given_sig) = rest.split_once('.')?;
    let expected = compute_sig(secret, payload);
    if !constant_time_eq(given_sig, &expected) {
        return None;
    }
    let bytes = URL_SAFE_NO_PAD.decode(payload).ok()?;
    let claims: PlaybackTicketClaims = serde_json::from_slice(&bytes).ok()?;
    if Utc::now().timestamp() > claims.exp {
        return None;
    }
    Some(claims)
}

fn compute_sig(secret: &str, payload: &str) -> String {
    let mut mac = HmacSha256::new_from_slice(secret.as_bytes()).expect("hmac accepts any key len");
    mac.update(payload.as_bytes());
    URL_SAFE_NO_PAD.encode(mac.finalize().into_bytes())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ticket_roundtrip_and_scope_lock() {
        let wid = Uuid::new_v4();
        let other = Uuid::new_v4();
        let (tok, ttl) = sign_playback_ticket("test-key", SpaceScope::Regular, wid, None, 14400);
        assert_eq!(ttl, 14400);
        let c = verify_playback_ticket("test-key", &tok).expect("should verify");
        assert!(c.matches_scope(SpaceScope::Regular, wid));
        assert!(!c.matches_scope(SpaceScope::Av, wid));
        assert!(!c.matches_scope(SpaceScope::Regular, other));
        assert!(verify_playback_ticket("wrong-key", &tok).is_none());
    }
}
