"""
EPINOIA Web Bridge — Blender → EPINOIA Dev Panel exporter
=========================================================
Install in Blender: Edit → Preferences → Add-ons → Install from Disk… → select this file,
then enable "EPINOIA Web Bridge". A new "EPINOIA Web" tab appears in the 3D Viewport sidebar (N).

What it does
------------
1. Exports the selected mesh objects (or all visible meshes if nothing is selected) as a
   web-ready binary .glb into  <project>/public/models/<slug>.glb
   - big backdrop / pedestal props larger than max_size_m (Cylinder, floors…) are skipped
   - heavy meshes are temporarily Weld + Decimate-collapsed to the triangle budget
     (modifiers are removed again afterwards — your .blend is not modified)
   - original materials, colors, textures (embedded), UVs, normals and animations are kept
2. Adds/updates an entry in  <project>/public/models/manifest.json  so the EPINOIA Dev Panel
   lists the model under  Products & 3D → Hosted Model Library.

After exporting (project folder defaults to G:\\EpinoiaHJW):
  • Live site (epinoiahorizon.com): open Dev Panel → Products & 3D → Upload Custom .GLB /
    .GLTF → Choose .GLB and select the exported file from public/models/ → Apply.
    (The live site cannot read files from your PC until they are uploaded or published.)
  • Local dev (http://localhost:5188): open Dev Panel → Products & 3D → Hosted Model Library →
    ↻ Refresh Library → pick the new model → Apply. Publishing to the live site needs a rebuild.
"""

bl_info = {
    "name": "EPINOIA Web Bridge",
    "author": "EPINOIA",
    "version": (1, 1),
    "blender": (3, 6, 0),
    "location": "View3D > Sidebar > EPINOIA Web",
    "description": "Export optimized, material-accurate GLB models straight to the EPINOIA website",
    "category": "Import-Export",
}

import json
import os
import re
import struct
import time

import bpy
from bpy.props import StringProperty, IntProperty, BoolProperty, FloatProperty
from bpy_extras.io_utils import ExportHelper  # noqa: F401  (kept for Blender addon conventions)

DEFAULT_PROJECT = os.environ.get("EPINOIA_PROJECT_DIR", r"G:\EpinoiaHJW")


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
        name="EPINOIA Project Folder",
        description="Folder containing the website project (public/models is written here)",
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
        row = layout.row(align=True)
        row.prop(self, "target_tris")
        row.prop(self, "max_size_m")
        layout.prop(self, "weld_before_decimate")
        layout.prop(self, "smooth_decimated")
        layout.label(text="Output: <project>/public/models/<slug>.glb + manifest.json", icon="INFO")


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
        project_dir = os.path.abspath(bpy.path.abspath((prefs.project_dir if prefs else DEFAULT_PROJECT) or DEFAULT_PROJECT))
        max_size = prefs.max_size_m if prefs else 1.0
        weld_first = prefs.weld_before_decimate if prefs else True
        smooth_after = prefs.smooth_decimated if prefs else True

        models_dir = os.path.join(project_dir, "public", "models")
        if not os.path.isdir(os.path.join(project_dir, "public")):
            self.report({"ERROR"}, f"EPINOIA project not found at: {project_dir} (set it in Add-on Preferences)")
            return {"CANCELLED"}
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

        # Update manifest.json consumed by the website Dev Panel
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
            "note": f"Blender {bpy.app.version_string} export · {size_mb} MB" + (f" · {tris_after:,} tris" if tris_after else ""),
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
            self.report({"WARNING"}, f"Model exported but manifest update failed: {exc}")

        note_skipped = f" · skipped props: {', '.join(skipped)}" if skipped else ""
        self.report(
            {"INFO"},
            f"Exported {filename} ({size_mb} MB, {tris_after or total_before:,} tris) → {models_dir}. "
            f"Live site: Dev Panel → Upload Custom .GLB with this file. Localhost: Refresh Hosted Model Library.{note_skipped}",
        )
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
        if prefs:
            layout.prop(prefs, "project_dir", text="Project Folder")
            col = layout.column(align=True)
            col.prop(prefs, "target_tris")
            col.prop(prefs, "max_size_m")
            col.prop(prefs, "weld_before_decimate")
            col.prop(prefs, "smooth_decimated")
        layout.separator()
        layout.prop(context.scene, "epinoia_export_name", text="Model Name")
        layout.operator("epinoia.export_web", icon="EXPORT")
        box = layout.box()
        box.label(text="Project folder defaults to G:\\EpinoiaHJW.", icon="INFO")
        box.label(text="GLB is saved to public/models/ automatically.", icon="INFO")
        box.label(text="Live site: upload that .glb in Dev Panel.", icon="INFO")
        box.label(text="Localhost: Refresh Hosted Model Library.", icon="INFO")
        box.label(text="Backdrop/pedestal props are skipped.", icon="INFO")
        box.label(text="Materials, colors & animation are kept.", icon="INFO")


classes = (EPINOIA_AddonPreferences, EPINOIA_OT_export_web, EPINOIA_PT_panel)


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
