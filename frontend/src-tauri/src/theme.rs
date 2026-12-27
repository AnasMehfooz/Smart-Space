//! The Windows theme for the app: light or dark, and the user's accent colour with its shades
//! (Settings > Personalization > Colors). The web view cannot read the accent itself (CSS AccentColor gives a
//! browser default), so the app asks here, at start and whenever the window gets focus again.

use serde::Serialize;

#[derive(Serialize, Default)]
pub struct SystemTheme {
    /// true when Windows apps use dark mode.
    pub dark: bool,
    /// The accent and its shades as "#rrggbb": light3, light2, light1, base, dark1, dark2, dark3.
    pub accent: Vec<String>,
}

#[tauri::command]
pub fn system_theme() -> SystemTheme {
    read()
}

#[cfg(windows)]
fn read() -> SystemTheme {
    const PERSONALIZE: &str = r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize";
    const ACCENT: &str = r"Software\Microsoft\Windows\CurrentVersion\Explorer\Accent";
    let dark = reg_value(PERSONALIZE, "AppsUseLightTheme").map(|b| b.first() == Some(&0)).unwrap_or(false);
    // AccentPalette: 8 colours of 4 bytes (R, G, B, A): Light3 … Dark3, then one unused.
    let accent = reg_value(ACCENT, "AccentPalette")
        .filter(|b| b.len() >= 28)
        .map(|b| b.chunks(4).take(7).map(|c| format!("#{:02x}{:02x}{:02x}", c[0], c[1], c[2])).collect())
        .unwrap_or_default();
    SystemTheme { dark, accent }
}

#[cfg(not(windows))]
fn read() -> SystemTheme {
    SystemTheme::default()
}

/// The raw bytes of a value under HKEY_CURRENT_USER, or None.
#[cfg(windows)]
fn reg_value(key: &str, name: &str) -> Option<Vec<u8>> {
    use windows_sys::Win32::System::Registry::{RegGetValueW, HKEY_CURRENT_USER, RRF_RT_ANY};
    let wide = |s: &str| s.encode_utf16().chain(std::iter::once(0)).collect::<Vec<u16>>();
    let (key, name) = (wide(key), wide(name));
    let mut buf = [0u8; 64];
    let mut len = buf.len() as u32;
    let status = unsafe {
        RegGetValueW(
            HKEY_CURRENT_USER,
            key.as_ptr(),
            name.as_ptr(),
            RRF_RT_ANY,
            std::ptr::null_mut(),
            buf.as_mut_ptr().cast(),
            &mut len,
        )
    };
    (status == 0).then(|| buf[..len as usize].to_vec())
}
