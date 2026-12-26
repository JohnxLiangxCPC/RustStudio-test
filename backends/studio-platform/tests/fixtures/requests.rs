use ashpd::zbus::{Connection, OwnedObjectPath, OwnedVariant, Variant, message::Header};
use std::collections::HashMap;
pub const ROOT: &str = "/org/freedesktop/portal/desktop";
pub type Options = HashMap<String, OwnedVariant>;
pub fn path(header: &Header<'_>, category: &str, token: &OwnedVariant) -> String {
    let sender = header
        .sender()
        .unwrap()
        .as_str()
        .trim_start_matches(':')
        .replace('.', "_");
    let id = token.downcast_ref::<&str>().unwrap();
    format!("{ROOT}/{category}/{sender}/{id}")
}

pub async fn respond(
    bus: &Connection,
    header: &Header<'_>,
    options: &Options,
    code: u32,
    fields: HashMap<&str, Variant<'_>>,
) -> OwnedObjectPath {
    let request: OwnedObjectPath = path(header, "request", &options["handle_token"])
        .try_into()
        .unwrap();
    bus.emit_signal(
        header.sender(),
        request.as_ref(),
        "org.freedesktop.portal.Request",
        "Response",
        &(code, fields),
    )
    .await
    .unwrap();
    request
}
