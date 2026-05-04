#!/usr/bin/env python3
"""
MPControl - Fix recursion bug: removes duplicate showView / initApp declarations.
Usage:  python3 fix_index.py index.html
"""
import sys, re, shutil, os

FILE = sys.argv[1] if len(sys.argv) > 1 else "index.html"

if not os.path.exists(FILE):
    print(f"ERROR: '{FILE}' no encontrado.")
    sys.exit(1)

shutil.copy(FILE, FILE + ".bak")
print(f"Backup creado: {FILE}.bak")

with open(FILE, "r", encoding="utf-8") as f:
    content = f.read()

original = content  # guardar para comparar

# ── Fix 1: add <script> if missing ─────────────────────────────────
js_marker = "// ════ CONFIG ════"
idx = content.find(js_marker)
if idx != -1:
    before = content[:idx]
    if before.count("<script") <= before.count("</script>"):
        content = content[:idx] + "<script>\n" + content[idx:]
        if "\n</body>" in content:
            content = content.replace("\n</body>", "\n</script>\n</body>", 1)
        print("✅ Fix 1: <script> tags añadidos")
    else:
        print("   Fix 1: <script> ya presente, OK")

# ── Fix 2: remove duplicate showView that causes infinite recursion ─
# Pattern:
#   const _origShowView = showView;
#   function showView(viewName, linkEl) {
#       _origShowView(viewName, linkEl);
#       ...
#   }
bad_showview = re.compile(
    r"\s*const _origShowView\s*=\s*showView;\s*"
    r"function showView\(viewName,\s*linkEl\)\s*\{[^}]*\}",
    re.DOTALL
)
new_content, n = bad_showview.subn("", content)
if n:
    content = new_content
    print("✅ Fix 2: showView duplicado eliminado")
else:
    print("   Fix 2: showView duplicado no encontrado (puede que ya esté ok)")

# ── Fix 3: remove duplicate initApp that causes infinite recursion ──
# Pattern:
#   const _origInitApp = initApp;
#   async function initApp() {
#       await _origInitApp();
#       ...
#   }
bad_initapp = re.compile(
    r"\s*const _origInitApp\s*=\s*initApp;\s*"
    r"async function initApp\(\)\s*\{[^}]*\}",
    re.DOTALL
)
new_content, n = bad_initapp.subn("", content)
if n:
    content = new_content
    print("✅ Fix 3: initApp duplicado eliminado")
else:
    print("   Fix 3: initApp duplicado no encontrado (puede que ya esté ok)")

# ── Fix 4: remove leftover _origLoaders and _titles blocks ─────────
# These reference functions that no longer exist after removing duplicates
bad_loaders = re.compile(
    r"\s*const _origLoaders\s*=\s*\{.*?\};\s*",
    re.DOTALL
)
content, n = bad_loaders.subn("", content)
if n: print("✅ Fix 4: _origLoaders eliminado")

bad_titles = re.compile(
    r"\s*const _titles\s*=\s*\{.*?\};\s*Object\.entries\(_titles\).*?\}\);\s*",
    re.DOTALL
)
content, n = bad_titles.subn("", content)
if n: print("✅ Fix 5: _titles/Object.entries eliminado")

# ── Fix 5: ensure _loadCuentasContablesInternal is called on initApp ─
# Since we removed the duplicate initApp, we need to make sure the original
# calls _loadCuentasContablesInternal. We patch inside the existing initApp.
orig_initapp_end = "await loadEmpresa(); await loadCatalogos(); loadDashboard();\n    }"
patched_initapp_end = "await loadEmpresa(); await loadCatalogos(); loadDashboard();\n        _loadCuentasContablesInternal();\n    }"
if orig_initapp_end in content and "_loadCuentasContablesInternal" not in content.split("async function initApp")[1].split("}")[0]:
    content = content.replace(orig_initapp_end, patched_initapp_end, 1)
    print("✅ Fix 6: _loadCuentasContablesInternal añadido al initApp original")

if content != original:
    with open(FILE, "w", encoding="utf-8") as f:
        f.write(content)
    print(f"\n✅ Archivo corregido: {FILE}")
else:
    print("\n⚠️  No se realizaron cambios (puede que ya esté corregido)")
