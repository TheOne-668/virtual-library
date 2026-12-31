use axum::http::StatusCode;
use axum::response::{IntoResponse, Response};
use axum::Json;
use serde_json::json;
use thiserror::Error;

pub type VlResult<T> = Result<T, VlError>;

#[derive(Debug, Error)]
pub enum VlError {
    #[error("未授权：{0}")]
    Unauthorized(String),
    #[error("无权限访问：{0}")]
    Forbidden(String),
    #[error("未找到资源：{0}")]
    NotFound(String),
    #[error("{0}")]
    Gone(String),
    #[error("请求参数无效：{0}")]
    BadRequest(String),
    #[error("上游服务错误：{0}")]
    Upstream(String),
    #[error("数据库错误：{0}")]
    Db(String),
    #[error("内部错误：{0}")]
    Internal(String),
}

impl VlError {
    pub fn status_code(&self) -> StatusCode {
        match self {
            VlError::Unauthorized(_) => StatusCode::UNAUTHORIZED,
            VlError::Forbidden(_) => StatusCode::FORBIDDEN,
            VlError::NotFound(_) => StatusCode::NOT_FOUND,
            VlError::Gone(_) => StatusCode::GONE,
            VlError::BadRequest(_) => StatusCode::BAD_REQUEST,
            VlError::Upstream(_) => StatusCode::BAD_GATEWAY,
            VlError::Db(_) | VlError::Internal(_) => StatusCode::INTERNAL_SERVER_ERROR,
        }
    }
}

impl IntoResponse for VlError {
    fn into_response(self) -> Response {
        let status = self.status_code();
        let detail = self.to_string();
        (status, Json(json!({ "detail": detail }))).into_response()
    }
}
