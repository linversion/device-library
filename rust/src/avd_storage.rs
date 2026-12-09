use sha2::{Digest, Sha256};
use std::{fs, os::unix::fs::MetadataExt, path::Path};
fn invalid(s: &str) -> std::io::Error {
    std::io::Error::other(s)
}
#[cfg(target_os = "macos")]
fn volume_id(path: &Path) -> std::io::Result<String> {
    use std::{ffi::CString, os::unix::ffi::OsStrExt};
    let path =
        CString::new(path.as_os_str().as_bytes()).map_err(|_| invalid("invalid_avd_path"))?;
    let mut attrs: libc::attrlist = unsafe { std::mem::zeroed() };
    attrs.bitmapcount = 5;
    attrs.volattr = libc::ATTR_VOL_UUID;
    let mut out = [0u8; 20];
    let rc = unsafe {
        libc::getattrlist(
            path.as_ptr(),
            (&mut attrs as *mut libc::attrlist).cast(),
            out.as_mut_ptr().cast(),
            out.len(),
            0,
        )
    };
    if rc != 0
        || u32::from_ne_bytes(out[0..4].try_into().unwrap()) != 20
        || out[4..].iter().all(|v| *v == 0)
    {
        return Err(invalid("AVD volume UUID unavailable"));
    }
    let hex = out[4..]
        .iter()
        .map(|v| format!("{v:02x}"))
        .collect::<String>();
    Ok(format!(
        "{}-{}-{}-{}-{}",
        &hex[..8],
        &hex[8..12],
        &hex[12..16],
        &hex[16..20],
        &hex[20..]
    ))
}
#[cfg(not(target_os = "macos"))]
fn volume_id(_: &Path) -> std::io::Result<String> {
    Err(invalid("AVD v2 storage identity cannot be verified"))
}
pub fn identity(path: &Path) -> std::io::Result<String> {
    let inode = path.metadata()?.ino();
    let digest = Sha256::digest(fs::read(path.join("config.ini"))?);
    Ok(format!("v2:{}:{inode}:{digest:x}", volume_id(path)?))
}

pub fn verify(name: &str, original: &Path, recorded: &str) -> std::io::Result<()> {
    let path = original.canonicalize()?;
    if recorded.starts_with("v2:") && original != path {
        return Err(invalid("AVD registration path is not canonical"));
    }
    if name.contains('/') || name.starts_with('-') {
        return Err(invalid("invalid_avd_name"));
    }
    verify_descriptor(
        &path
            .parent()
            .ok_or_else(|| invalid("invalid_avd_path"))?
            .join(format!("{name}.ini")),
        &path,
        recorded,
    )
}
pub fn verify_descriptor(descriptor: &Path, path: &Path, recorded: &str) -> std::io::Result<()> {
    let descriptor = fs::read_to_string(descriptor)?;
    let locations: Vec<_> = descriptor
        .lines()
        .filter_map(|s| s.split_once('='))
        .filter(|(k, _)| k.trim() == "path")
        .map(|(_, v)| Path::new(v.trim()))
        .collect();
    if locations.len() != 1 || !locations[0].is_absolute() || locations[0].canonicalize()? != path {
        return Err(invalid(
            "AVD launch descriptor does not point to registered storage",
        ));
    }
    let meta = path.metadata()?;
    if !meta.is_dir() {
        return Err(invalid("AVD storage path is not a directory"));
    }
    let digest = Sha256::digest(fs::read(path.join("config.ini"))?);
    let prefix = if recorded.starts_with("v2:") {
        format!("v2:{}", volume_id(path)?)
    } else {
        meta.dev().to_string()
    };
    let after = path.metadata()?;
    if (meta.ino(), meta.dev()) != (after.ino(), after.dev())
        || format!("{prefix}:{}:{digest:x}", meta.ino()) != recorded
    {
        return Err(invalid("AVD storage identity changed"));
    }
    Ok(())
}
