use crate::{android, avd_storage, runtime::*};
use serde_json::{json, Value};
use std::{
    collections::BTreeMap,
    env, fs,
    path::{Path, PathBuf},
};

fn ini<'a>(text: &'a str, key: &str) -> Option<&'a str> {
    text.lines()
        .filter_map(|line| line.split_once('='))
        .find(|(k, _)| k.trim() == key)
        .map(|(_, v)| v.trim())
}

fn avd(descriptor: &Path, sdk: &Path) -> Option<Value> {
    let name = descriptor.file_stem()?.to_str()?;
    let text = fs::read_to_string(descriptor).ok()?;
    let path = Path::new(ini(&text, "path")?).canonicalize().ok()?;
    let identity = avd_storage::identity(&path).ok()?;
    avd_storage::verify(name, &path, &identity).ok()?;
    let mut caps = json!({});
    if let Some(api) = ini(&text, "target").and_then(|t| t.strip_prefix("android-")) {
        caps["api"] = json!(api);
    }
    Some(
        json!({"kind":"emulator","alias":name,"spec":{"avd_name":name,"avd_path":path,"avd_identity":identity,"sdk_root":sdk,"capabilities":caps}}),
    )
}

pub fn scan() -> Result<Value> {
    let home = home()?;
    let sdk = ["ANDROID_HOME", "ANDROID_SDK_ROOT"]
        .iter()
        .find_map(env::var_os)
        .map(PathBuf::from)
        .unwrap_or_else(|| home.join("Library/Android/sdk"));
    let root = env::var_os("ANDROID_AVD_HOME")
        .map(PathBuf::from)
        .unwrap_or_else(|| {
            env::var_os("ANDROID_USER_HOME")
                .map(PathBuf::from)
                .unwrap_or_else(|| home.join(".android"))
                .join("avd")
        });
    let mut devices = Vec::new();
    let mut notices = Vec::new();
    let mut phones = BTreeMap::<String, Value>::new();
    match android::transports() {
        Err(_) => notices.push("adb_unavailable".to_string()),
        Ok(transports) => {
            for t in transports {
                let serial = t["serial"].as_str().unwrap_or("");
                if serial.starts_with("emulator-")
                    || serial.contains(':')
                    || serial.contains("._adb")
                {
                    continue;
                }
                if t["online"] != true {
                    notices.push(format!(
                        "{}: {}",
                        t["status"].as_str().unwrap_or("offline"),
                        serial
                    ));
                    continue;
                }
                let prop = |key| {
                    android::adb(&t, &["shell", "getprop", key])
                        .ok()
                        .map(|s| s.trim().to_owned())
                };
                if prop("ro.kernel.qemu").as_deref() == Some("1") {
                    continue;
                }
                let (Some(hw), Some(model)) = (
                    prop("ro.serialno").filter(|s| !s.is_empty() && s != "unknown"),
                    prop("ro.product.model").filter(|s| !s.is_empty()),
                ) else {
                    notices.push(format!("identity_unavailable: {serial}"));
                    continue;
                };
                let phone = phones.entry(hw.clone()).or_insert_with(|| {
                    let mut caps = json!({});
                    if let Some(api) = prop("ro.build.version.sdk").filter(|s| !s.is_empty()) {
                        caps["api"] = json!(api);
                    }
                    json!({
                        "kind": "physical",
                        "alias": model,
                        "spec": {"hardware_serial": hw, "model": model, "capabilities": caps, "serials": []}
                    })
                });
                phone["spec"]["serials"]
                    .as_array_mut()
                    .unwrap()
                    .push(json!(serial));
            }
        }
    }
    devices.extend(phones.into_values());
    if let Ok(entries) = fs::read_dir(root) {
        let mut paths = entries
            .flatten()
            .map(|e| e.path())
            .filter(|p| p.extension().is_some_and(|e| e == "ini"))
            .collect::<Vec<_>>();
        paths.sort();
        for path in paths {
            if !sdk.join("emulator/emulator").is_file() {
                notices.push("emulator_sdk_missing".into());
                break;
            }
            if let Some(d) = avd(&path, &sdk) {
                devices.push(d);
            } else {
                notices.push(format!("invalid_avd: {}", path.display()));
            }
        }
    }
    Ok(json!({"devices":devices,"notices":notices}))
}

#[cfg(all(test, target_os = "macos"))]
mod tests {
    use super::*;
    #[test]
    fn discovers_verified_descriptor_and_omits_invalid_registration() {
        let root = env::temp_dir().join(random_id(16).unwrap());
        fs::create_dir(&root).unwrap();
        let storage = root.join("different-storage-name.avd");
        fs::create_dir(&storage).unwrap();
        fs::write(storage.join("config.ini"), "AvdId=Tablet\n").unwrap();
        let descriptor = root.join("Tablet.ini");
        fs::write(
            &descriptor,
            format!("path={}\ntarget=android-35\n", storage.display()),
        )
        .unwrap();
        let found = avd(&descriptor, &root).unwrap();
        assert_eq!(found["alias"], "Tablet");
        assert_eq!(found["spec"]["capabilities"]["api"], "35");
        crate::android::verify_avd(&found["spec"]).unwrap();
        // Replacing the directory with an identical config must invalidate its registration.
        let old_storage = root.join("previous.avd");
        fs::rename(&storage, &old_storage).unwrap();
        fs::create_dir(&storage).unwrap();
        fs::copy(old_storage.join("config.ini"), storage.join("config.ini")).unwrap();
        assert!(crate::android::verify_avd(&found["spec"]).is_err());
        fs::remove_dir_all(&storage).unwrap();
        fs::rename(&old_storage, &storage).unwrap();
        crate::android::verify_avd(&found["spec"]).unwrap();
        fs::write(storage.join("config.ini"), "AvdId=Replaced\n").unwrap();
        assert!(crate::android::verify_avd(&found["spec"]).is_err());
        fs::write(&descriptor, "path=/absent-device-library-test-storage\n").unwrap();
        assert!(avd(&descriptor, &root).is_none());
        fs::remove_dir_all(root).unwrap();
    }
}
