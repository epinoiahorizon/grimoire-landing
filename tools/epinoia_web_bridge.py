"""
EPINOIA Web Bridge — Blender → EPINOIA Dev Panel exporter
=========================================================
Install in Blender: Edit → Preferences → Add-ons → Install from Disk… → select this file,
then enable "EPINOIA Web Bridge". A new "EPINOIA Web" tab appears in the 3D Viewport sidebar (N).

What it does
------------
1. Exports the selected mesh objects (or all visible meshes if nothing is selected) as a
   web-ready binary .glb — works on ANY computer with zero folder setup:
     • Default: saves to  Documents/EPINOIA Exports/<slug>.glb  (created automatically)
     • Optional: if you set a local EPINOIA website project folder (one containing
       "public/"), the .glb is written to  <project>/public/models/<slug>.glb  instead.
   - big backdrop / pedestal props larger than max_size_m (Cylinder, floors…) are skipped
   - heavy meshes are temporarily Weld + Decimate-collapsed to the triangle budget
     (modifiers are removed again afterwards — your .blend is not modified)
   - original materials, colors, textures (embedded), UVs, normals and animations are kept
2. When exporting into a local website project, also updates
   <project>/public/models/manifest.json for  Products & 3D → Hosted Model Library.

After exporting (the exact folder is shown in Blender's report & the EPINOIA Web panel):
  • Live site (epinoiahorizon.com): open Dev Panel → Products & 3D → Upload Custom .GLB /
    .GLTF → Choose .GLB and pick the exported .glb → Apply. It appears immediately.
  • Local website project (localhost): Dev Panel → Products & 3D → Hosted Model Library →
    ↻ Refresh Library → pick the new model → Apply. Publishing to live needs a rebuild.
"""

bl_info = {
    "name": "EPINOIA Web Bridge",
    "author": "EPINOIA",
    "version": (1, 2),
    "blender": (3, 6, 0),
    "location": "View3D > Sidebar > EPINOIA Web",
    "description": "Export optimized, material-accurate GLB models from Blender for the EPINOIA website",
    "category": "Import-Export",
}

import json
import os
import re
import struct
import subprocess
import time

import bpy
from bpy.props import StringProperty, IntProperty, BoolProperty, FloatProperty
from bpy_extras.io_utils import ExportHelper  # noqa: F401  (kept for Blender addon conventions)

# Optional overrides (both are opt-in — the defaults work on any computer):
#   EPINOIA_EXPORT_DIR   → folder used when no local website project is configured
#   EPINOIA_PROJECT_DIR  → initial value for the optional local website project folder
DEFAULT_EXPORT_DIR = os.environ.get("EPINOIA_EXPORT_DIR", "").strip()
DEFAULT_PROJECT = os.environ.get("EPINOIA_PROJECT_DIR", "").strip()


def _default_export_dir():
    """Folder that works on any PC without any project setup: Documents/EPINOIA Exports."""
    if DEFAULT_EXPORT_DIR:
        return os.path.abspath(os.path.expanduser(DEFAULT_EXPORT_DIR))
    home = os.path.expanduser("~")
    documents = os.path.join(home, "Documents")
    base = documents if os.path.isdir(documents) else home
    return os.path.join(base, "EPINOIA Exports")


def _resolve_export_targets(project_dir):
    """Decides where to write the .glb.

    Returns (models_dir, write_manifest, project_used, requested_project).
    - If a local website project folder is configured and valid (contains public/ or is public/),
      export to <project>/public/models + update manifest.json.
    - Otherwise export to the per-user default folder (works on any PC, no setup needed).
    """
    requested = (project_dir or "").strip()
    if requested:
        candidate = os.path.abspath(bpy.path.abspath(os.path.expanduser(requested)))
        if os.path.isdir(os.path.join(candidate, "public")):
            return os.path.join(candidate, "public", "models"), True, candidate, requested
        if os.path.basename(candidate).lower() == "public" and os.path.isdir(candidate):
            return os.path.join(candidate, "models"), True, candidate, requested
    return _default_export_dir(), False, None, requested


def _reveal_folder(folder):
    """Opens a folder in the OS file manager (Explorer / Finder / xdg-open)."""
    os.makedirs(folder, exist_ok=True)
    try:
        if os.name == "nt":
            os.startfile(folder)  # type: ignore[attr-defined]
        elif sys_platform() == "darwin":
            subprocess.Popen(["open", folder])
        else:
            subprocess.Popen(["xdg-open", folder])
        return True
    except Exception:
        return False


def sys_platform():
    import sys

    return sys.platform


def _slugify(text):
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", str(text or "model")).strip("-").lower()
    return slug or "model"


def _prefs(context):
    addon = context.preferences.addons.get(__name__)
    return addon.preferences if addon else None


def _triangle_estimate(obj):
    try:
        return sum(max(0, len(p.vertices) - 2) for p in obj.data.polygons)
    except Exception:
        return 0


def _glb_stats(filepath):
    """Reads triangle count & byte size from the exported GLB."""
    try:
        with open(filepath, "rb") as fh:
            data = fh.read()
        magic, version, total = struct.unpack_from("<III", data, 0)
        if magic != 0x46546C67:
            return len(data), None
        chunk_len, chunk_type = struct.unpack_from("<II", data, 12)
        doc = json.loads(data[20 : 20 + chunk_len].decode("utf-8", "replace"))
        accessors = doc.get("accessors", [])
        tris = 0
        for mesh in doc.get("meshes", []):
            for prim in mesh.get("primitives", []):
                mode = prim.get("mode", 4)
                if mode != 4:
                    continue
                if "indices" in prim:
                    tris += accessors[prim["indices"]].get("count", 0) // 3
                elif prim.get("attributes", {}).get("POSITION") is not None:
                    tris += accessors[prim["attributes"]["POSITION"]].get("count", 0) // 3
        return len(data), tris
    except Exception:
        try:
            return os.path.getsize(filepath), None
        except Exception:
            return None, None


class EPINOIA_AddonPreferences(bpy.types.AddonPreferences):
    bl_idname = __name__

    project_dir: StringProperty(
        name="Local Project Folder (optional)",
        description="Optional: folder of a local EPINOIA website project (contains public/). Leave blank to export to Documents/EPINOIA Exports — works on any PC",
        default=DEFAULT_PROJECT,
        subtype="DIR_PATH",
    )
    target_tris: IntProperty(
        name="Triangle Budget",
        description="Heavy meshes are decimated together to stay under this total triangle count",
        default=380000,
        min=5000,
        max=20000000,
    )
    max_size_m: FloatProperty(
        name="Skip Props Larger Than (m)",
        description="Backdrop / pedestal objects bigger than this are excluded from the export",
        default=1.0,
        min=0.05,
        max=100.0,
    )
    weld_before_decimate: BoolProperty(
        name="Weld Duplicated Vertices First",
        description="Merge split glTF vertices before decimating (recommended for imported GLB meshes)",
        default=True,
    )
    smooth_decimated: BoolProperty(
        name="Smooth Shading After Decimate",
        description="Force smooth shading on decimated meshes so metal stays clean",
        default=True,
    )

    def draw(self, context):
        layout = self.layout
        layout.prop(self, "project_dir")
        layout.label(text="Leave blank to export to Documents/EPINOIA Exports (works on any PC).", icon="INFO")
        layout.label(text="Set a local website project folder (with public/) to also update public/models + manifest.", icon="INFO")
        row = layout.row(align=True)
        row.prop(self, "target_tris")
        row.prop(self, "max_size_m")
        layout.prop(self, "weld_before_decimate")
        layout.prop(self, "smooth_decimated")
        dest, has_manifest, _, _ = _resolve_export_targets(self.project_dir)
        layout.label(text=f"Export folder: {dest}", icon="FILE_FOLDER")
        if has_manifest:
            layout.label(text="Also writes manifest.json for Hosted Model Library.", icon="CHECKMARK")


class EPINOIA_OT_export_web(bpy.types.Operator):
    bl_idname = "epinoia.export_web"
    bl_label = "Export to EPINOIA Web"
    bl_description = "Optimize selected jewelry meshes and export them into the EPINOIA website model library"
    bl_options = {"REGISTER"}

    model_name: StringProperty(name="Model Name", default="")
    file_slug: StringProperty(name="File Slug", default="")
    target_tris: IntProperty(name="Triangle Budget", default=380000, min=5000, max=20000000)

    def invoke(self, context, event):
        prefs = _prefs(context)
        if not self.model_name:
            self.model_name = getattr(context.scene, "epinoia_export_name", "") or "Jewelry Model"
        if not self.file_slug:
            self.file_slug = _slugify(self.model_name)
        if prefs:
            self.target_tris = prefs.target_tris
        return context.window_manager.invoke_props_dialog(self, width=360)

    def draw(self, context):
        layout = self.layout
        layout.prop(self, "model_name")
        layout.prop(self, "file_slug")
        layout.prop(self, "target_tris")

    def execute(self, context):
        prefs = _prefs(context)
        project_setting = (prefs.project_dir if prefs else DEFAULT_PROJECT) or ""
        models_dir, write_manifest, project_used, requested_project = _resolve_export_targets(project_setting)
        max_size = prefs.max_size_m if prefs else 1.0
        weld_first = prefs.weld_before_decimate if prefs else True
        smooth_after = prefs.smooth_decimated if prefs else True

        os.makedirs(models_dir, exist_ok=True)

        scene = context.scene
        view_layer = context.view_layer
        candidates = [o for o in context.selected_objects if o.type == "MESH"]
        if not candidates:
            candidates = [o for o in scene.objects if o.type == "MESH" and o.visible_get() and not o.hide_render]
        if not candidates:
            self.report({"ERROR"}, "No mesh objects to export — select your jewelry meshes first.")
            return {"CANCELLED"}

        # Never export backdrop / pedestal props larger than max_size
        targets = []
        skipped = []
        for obj in candidates:
            dims = [abs(v) * s for v, s in zip(obj.dimensions, obj.matrix_world.to_scale())] if obj.dimensions else [0, 0, 0]
            if max(dims) > max_size:
                skipped.append(obj.name)
            else:
                targets.append(obj)
        if not targets:
            self.report({"ERROR"}, "Every selected mesh is larger than 'Skip Props Larger Than' — select the jewelry meshes.")
            return {"CANCELLED"}

        tris_before = {o.name: _triangle_estimate(o) for o in targets}
        total_before = sum(tris_before.values())
        ratio = min(1.0, float(self.target_tris) / float(total_before)) if total_before > 0 else 1.0

        added_mods = []
        prev_active = view_layer.objects.active
        prev_selection = list(context.selected_objects)

        # Keep full hierarchy: include parents (Empties) so transforms & animations resolve
        export_objects = list(targets)
        for obj in list(targets):
            parent = obj.parent
            while parent is not None:
                if parent not in export_objects:
                    export_objects.append(parent)
                parent = parent.parent

        try:
            if ratio < 0.999:
                for obj in targets:
                    if tris_before.get(obj.name, 0) <= 8000:
                        continue
                    view_layer.objects.active = obj
                    if weld_first:
                        weld = obj.modifiers.new("EPINOIA_WebWeld", "WELD")
                        weld.merge_threshold = 1e-5
                        added_mods.append((obj, weld))
                    dec = obj.modifiers.new("EPINOIA_WebDecimate", "DECIMATE")
                    dec.decimate_type = "COLLAPSE"
                    dec.ratio = ratio
                    dec.use_collapse_triangulate = True
                    added_mods.append((obj, dec))
            # Select only export objects for the exporter
            bpy.ops.object.select_all(action="DESELECT")
            for obj in export_objects:
                obj.select_set(True)

            slug = _slugify(self.file_slug or self.model_name or "model")
            filename = f"{slug}.glb"
            out_path = os.path.join(models_dir, filename)

            kwargs = dict(
                filepath=out_path,
                export_format="GLB",
                use_selection=True,
                export_apply=True,
                export_animations=True,
                export_skins=True,
                export_morph=True,
                export_cameras=False,
                export_lights=False,
                export_extras=False,
                export_yup=True,
                export_texcoords=True,
                export_normals=True,
                export_tangents=False,
                export_materials="EXPORT",
            )
            try:
                bpy.ops.export_scene.gltf(**kwargs)
            except TypeError:
                bpy.ops.export_scene.gltf(
                    filepath=out_path,
                    export_format="GLB",
                    use_selection=True,
                    export_apply=True,
                    export_animations=True,
                )
        except Exception as exc:
            self.report({"ERROR"}, f"Export failed: {exc}")
            return {"CANCELLED"}
        finally:
            for obj, mod in reversed(added_mods):
                try:
                    obj.modifiers.remove(mod)
                except Exception:
                    pass
            if smooth_after and ratio < 0.999:
                for obj in targets:
                    try:
                        for poly in obj.data.polygons:
                            poly.use_smooth = True
                    except Exception:
                        pass
            bpy.ops.object.select_all(action="DESELECT")
            for obj in prev_selection:
                try:
                    obj.select_set(True)
                except Exception:
                    pass
            view_layer.objects.active = prev_active

        size_bytes, tris_after = _glb_stats(out_path)
        size_mb = round((size_bytes or 0) / 1024 / 1024, 2)

        manifest_warning = None
        if write_manifest:
            # Update manifest.json consumed by the website Dev Panel (local website project only)
            manifest_path = os.path.join(models_dir, "manifest.json")
            manifest = {"models": []}
            if os.path.isfile(manifest_path):
                try:
                    with open(manifest_path, "r", encoding="utf-8") as fh:
                        loaded = json.load(fh)
                    if isinstance(loaded, dict) and isinstance(loaded.get("models"), list):
                        manifest = loaded
                except Exception:
                    pass

            entry = {
                "id": slug,
                "name": self.model_name or slug,
                "file": f"/models/{filename}",
                "productId": "",
                "source": bpy.data.filepath or "Blender scene",
                "note": f"Blender {bpy.app.version_string} export · {size_mb} MB"
                + (f" · {tris_after:,} tris" if tris_after else ""),
                "sizeBytes": size_bytes,
                "triangles": tris_after,
                "exportedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
            models = [m for m in manifest["models"] if m.get("file") != entry["file"] and m.get("id") != slug]
            models.insert(0, entry)
            manifest["models"] = models
            try:
                with open(manifest_path, "w", encoding="utf-8") as fh:
                    json.dump(manifest, fh, indent=2)
            except Exception as exc:
                manifest_warning = exc

        note_skipped = f" · skipped props: {', '.join(skipped)}" if skipped else ""
        display_dir = os.path.normpath(models_dir)
        if write_manifest:
            where = "Local project: Dev Panel → Products & 3D → Hosted Model Library → ↻ Refresh Library → pick this model"
        else:
            prefix = (
                f"Project folder not found ({requested_project}) — saved to the default export folder instead. "
                if requested_project
                else ""
            )
            where = (
                prefix
                + "Now open Dev Panel → Products & 3D → Upload Custom .GLB / .GLTF → Choose .GLB and select this file → Apply"
            )
        self.report(
            {"INFO"},
            f"Exported {filename} ({size_mb} MB, {tris_after or total_before:,} tris) → {display_dir}. {where}.{note_skipped}",
        )
        if manifest_warning:
            self.report({"WARNING"}, f"Model exported but manifest update failed: {manifest_warning}")
        return {"FINISHED"}


class EPINOIA_OT_open_export_folder(bpy.types.Operator):
    bl_idname = "epinoia.open_export_folder"
    bl_label = "Open Export Folder"
    bl_description = "Open the EPINOIA export folder in your file manager"
    bl_options = {"REGISTER"}

    def execute(self, context):
        prefs = _prefs(context)
        models_dir, _, _, _ = _resolve_export_targets((prefs.project_dir if prefs else DEFAULT_PROJECT) or "")
        try:
            os.makedirs(models_dir, exist_ok=True)
        except Exception as exc:
            self.report({"ERROR"}, f"Could not create export folder: {models_dir} ({exc})")
            return {"CANCELLED"}
        if _reveal_folder(models_dir):
            self.report({"INFO"}, f"Opened export folder: {models_dir}")
        else:
            self.report({"INFO"}, f"Export folder: {models_dir}")
        return {"FINISHED"}


class EPINOIA_PT_panel(bpy.types.Panel):
    bl_label = "EPINOIA Web Bridge"
    bl_idname = "EPINOIA_PT_web_bridge"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "EPINOIA Web"

    def draw(self, context):
        layout = self.layout
        prefs = _prefs(context)
        project_setting = ""
        if prefs:
            layout.prop(prefs, "project_dir", text="Local Project (optional)")
            project_setting = prefs.project_dir or ""
        dest_dir, has_manifest, _, _ = _resolve_export_targets(project_setting)
        dest_norm = os.path.normpath(dest_dir)
        box = layout.box()
        box.label(text="Export folder:", icon="FILE_FOLDER")
        if len(dest_norm) > 48:
            box.label(text="…" + dest_norm[-47:])
        else:
            box.label(text=dest_norm)
        box.operator("epinoia.open_export_folder", icon="FILE_FOLDER")
        if has_manifest:
            box.label(text="Writes public/models + manifest.json.", icon="CHECKMARK")
        else:
            box.label(text="No project folder setup needed.", icon="INFO")
        layout.separator()
        layout.prop(context.scene, "epinoia_export_name", text="Model Name")
        layout.operator("epinoia.export_web", icon="EXPORT")
        tips = layout.box()
        tips.label(text="After export: Dev Panel → Upload Custom .GLB,", icon="INFO")
        tips.label(text="pick the .glb from the export folder above.", icon="INFO")
        tips.label(text="Local project set? Refresh Hosted Model Library.", icon="INFO")
        tips.label(text="Backdrop props skipped; materials/animation kept.", icon="INFO")


classes = (EPINOIA_AddonPreferences, EPINOIA_OT_export_web, EPINOIA_OT_open_export_folder, EPINOIA_PT_panel)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Scene.epinoia_export_name = StringProperty(
        name="EPINOIA Model Name",
        description="Display name for the exported model in the website Dev Panel",
        default="Jewelry Model",
    )


def unregister():
    try:
        del bpy.types.Scene.epinoia_export_name
    except Exception:
        pass
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)


if __name__ == "__main__":
    register()
