//! Puts the icon (resources/pmm.ico, drawn by scripts/make_icon.py) into pmm.exe.

fn main() {
    println!("cargo:rerun-if-changed=build.rs");
    println!("cargo:rerun-if-changed=resources/pmm.rc");
    println!("cargo:rerun-if-changed=resources/pmm.ico");
    embed_resource::compile("resources/pmm.rc", embed_resource::NONE)
        .manifest_optional()
        .unwrap();
}
