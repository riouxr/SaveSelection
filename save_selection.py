import bpy
import os

# Object types affected by the transform options (cameras and lights are not).
TRANSFORM_TYPES = {
    'MESH', 'CURVE', 'CURVES', 'SURFACE', 'META', 'FONT', 'POINTCLOUD', 'VOLUME',
    'GPENCIL', 'GREASEPENCIL', 'ARMATURE', 'LATTICE', 'EMPTY',
}

def get_selected_collections(context):
    """
    Uses a temporary override to obtain selected collections from the Outliner.
    Returns a list of bpy.types.Collection that are both selected and visible.
    """
    selected = []
    outliner_area = next((area for area in context.window.screen.areas if area.type == 'OUTLINER'), None)
    if outliner_area:
        region = next((r for r in outliner_area.regions if r.type == 'WINDOW'), None)
        with context.temp_override(window=context.window, screen=context.screen, area=outliner_area, region=region):
            if hasattr(bpy.context, "selected_ids"):
                for id_item in bpy.context.selected_ids:
                    if isinstance(id_item, bpy.types.Collection) and not id_item.hide_viewport:
                        selected.append(id_item)
    return selected

def find_parent_collection(target, current):
    """
    Recursively search for the parent of 'target' starting from 'current'.
    Returns the parent collection if found, or None otherwise.
    """
    for child in current.children:
        if child == target:
            return current
        result = find_parent_collection(target, child)
        if result is not None:
            return result
    return None

def create_temp_scene(name="TempExportScene"):
    """
    Create the empty scene used to hold the export.

    Deliberately NOT bpy.data.scenes.new(): a scene built that way crashes
    bpy.data.libraries.write() in Blender 5.2 (EXCEPTION_ACCESS_VIOLATION), even
    when the scene is completely empty. Copying an existing scene produces one the
    writer accepts, so we copy the current scene and strip it back to empty.

    Everything that could drag unrelated datablocks into the export (camera, world,
    sequence editor, markers, compositor tree, linked collections/objects) is cleared,
    so the result is equivalent to a fresh scene apart from render settings.
    """
    temp_scene = bpy.context.scene.copy()
    temp_scene.name = name

    # Drop pointers that would otherwise pull in unwanted dependencies.
    temp_scene.camera = None
    temp_scene.world = None
    for clear in (temp_scene.sequence_editor_clear, temp_scene.timeline_markers.clear):
        try:
            clear()
        except Exception:
            pass
    for attr in ("node_tree", "compositing_node_group"):
        if hasattr(temp_scene, attr):
            try:
                setattr(temp_scene, attr, None)
            except Exception:
                pass

    # Empty the master collection: the copy starts out sharing the source scene's contents.
    temp_root = temp_scene.collection
    for child in list(temp_root.children):
        temp_root.children.unlink(child)
    for obj in list(temp_root.objects):
        temp_root.objects.unlink(obj)

    return temp_scene

def apply_transforms(obj, place_origin, zero_rot, unit_scale):
    """Reset the requested transform channels of 'obj'."""
    if place_origin:
        obj.location = (0.0, 0.0, 0.0)
    if zero_rot:
        obj.rotation_euler = (0.0, 0.0, 0.0)
        obj.rotation_quaternion = (1.0, 0.0, 0.0, 0.0)
        obj.rotation_axis_angle = (0.0, 0.0, 1.0, 0.0)
    if unit_scale:
        obj.scale = (1.0, 1.0, 1.0)

def save_selected_mesh(filepath, place_origin=False, zero_rot=False, unit_scale=False):
    """
    Write the selected objects, and the selected collections that contain them,
    to a new .blend file. The working file is restored even if the export fails.

    Returns the path written. Raises ValueError if there is nothing to export or
    the path is the file currently open, RuntimeError/OSError if writing fails.
    """
    context = bpy.context

    # Automatically add .blend extension if it's missing.
    filepath = bpy.path.abspath(filepath)
    if not filepath.lower().endswith('.blend'):
        filepath += '.blend'

    # Never replace the open file with just the selection.
    if bpy.data.filepath and (
        os.path.normcase(os.path.abspath(filepath))
        == os.path.normcase(os.path.abspath(bpy.data.filepath))
    ):
        raise ValueError("Cannot overwrite the file that is currently open")

    sel_objs = list(context.selected_objects)
    if not sel_objs:
        raise ValueError("No objects selected")
    sel_set = set(sel_objs)

    # Keep only collections that directly contain a selected object. The scene's
    # root collection is skipped: it can't be renamed or duplicated.
    valid_colls = [
        coll for coll in get_selected_collections(context)
        if not coll.is_embedded_data and any(obj in sel_set for obj in coll.objects)
    ]

    orig_names = {}
    orig_transforms = []
    dup_colls = {}
    temp_scene = create_temp_scene()
    try:
        temp_root = temp_scene.collection

        # Duplicate each collection under its original name. Names are unique, so
        # the original is renamed first (linked ones have their own namespace).
        for coll in valid_colls:
            name = coll.name
            if coll.library is None:
                orig_names[coll] = name
                coll.name = name + "_temp"
            dup = bpy.data.collections.new(name)
            dup_colls[coll] = dup
            for obj in coll.objects:
                if obj in sel_set:
                    dup.objects.link(obj)

        # Rebuild the hierarchy: nest under the parent if it is exported too.
        for coll, dup in dup_colls.items():
            parent = find_parent_collection(coll, context.scene.collection)
            parent_dup = dup_colls.get(parent)
            (parent_dup or temp_root).children.link(dup)

        # Objects that aren't in an exported collection go at the root.
        in_dup = {obj for dup in dup_colls.values() for obj in dup.objects}
        for obj in sel_objs:
            if obj not in in_dup:
                temp_root.objects.link(obj)

        # Blender 5.2 crashes when writing a scene whose view layers were never
        # synced with its collections. Setting the active object syncs them.
        # Don't use view_layer.update() here: it evaluates the objects and
        # invalidates simulation caches.
        active = context.view_layer.objects.active
        if active not in sel_set:
            active = sel_objs[0]
        for view_layer in temp_scene.view_layers:
            view_layer.objects.active = active

        if place_origin or zero_rot or unit_scale:
            for obj in sel_objs:
                if obj.type not in TRANSFORM_TYPES:
                    continue
                orig_transforms.append((
                    obj,
                    obj.location.copy(),
                    obj.rotation_euler.copy(),
                    obj.rotation_quaternion.copy(),
                    tuple(obj.rotation_axis_angle),
                    obj.scale.copy(),
                ))
                apply_transforms(obj, place_origin, zero_rot, unit_scale)

        bpy.data.libraries.write(
            filepath, {temp_scene, *dup_colls.values()}, path_remap='RELATIVE')
    finally:
        for obj, loc, euler, quat, axis_angle, scale in orig_transforms:
            obj.location = loc
            obj.rotation_euler = euler
            obj.rotation_quaternion = quat
            obj.rotation_axis_angle = axis_angle
            obj.scale = scale
        bpy.data.scenes.remove(temp_scene)
        for dup in dup_colls.values():
            bpy.data.collections.remove(dup)
        # Only possible once the duplicates have released the names.
        for coll, name in orig_names.items():
            coll.name = name

    return filepath
