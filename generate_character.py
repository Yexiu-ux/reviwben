import bpy
import mathutils

def clear_scene():
    # Clear all objects
    bpy.ops.object.select_all(action='SELECT')
    bpy.ops.object.delete(use_global=False)

def create_head():
    # Create head as a UV sphere
    bpy.ops.mesh.primitive_uv_sphere_add(
        radius=0.5,
        location=(0, 0, 1.5),
        segments=32,
        ring_count=16
    )
    head = bpy.context.active_object
    head.name = "Head"
    return head

def create_body():
    # Create body as a cylinder
    bpy.ops.mesh.primitive_cylinder_add(
        radius=0.3,
        depth=1.0,
        location=(0, 0, 0.5)
    )
    body = bpy.context.active_object
    body.name = "Body"
    return body

def create_eyes():
    # Create simple eyes as UV spheres
    eyes = []
    for i in range(-1, 2, 2):  # left and right
        bpy.ops.mesh.primitive_uv_sphere_add(
            radius=0.05,
            location=(i * 0.2, 0.3, 1.6),
            segments=16,
            ring_count=8
        )
        eye = bpy.context.active_object
        eye.name = f"Eye_{i}"
        eyes.append(eye)
    return eyes

def create_mouth():
    # Create mouth as a UV sphere cut in half
    bpy.ops.mesh.primitive_uv_sphere_add(
        radius=0.15,
        location=(0, -0.1, 1.5),
        segments=16,
        ring_count=8
    )
    mouth = bpy.context.active_object
    mouth.name = "Mouth"
    return mouth

def setup_materials():
    # Create simple materials
    for obj in bpy.context.scene.objects:
        if obj.type == 'MESH':
            mat = bpy.data.materials.new(name=f"Mat_{obj.name}")
            mat.diffuse_color = (0.8, 0.85, 1.0)  # Light blue
            obj.data.materials.append(mat)

def main():
    clear_scene()
    head = create_head()
    body = create_body()
    eyes = create_eyes()
    mouth = create_mouth()
    setup_materials()
    # Set camera
    bpy.ops.object.camera_add(location=(0, -2, 1), rotation=(1.0, 0, 0))
    cam = bpy.context.active_object
    cam.name = "Camera"

    # Set light
    bpy.ops.object.light_add(type='SUN', location=(2, -2, 2))
    sun = bpy.context.active_object
    sun.data.energy = 5

    # Set render settings
    scene = bpy.context.scene
    scene.render.engine = 'CYCLES'
    scene.cycles.samples = 10

    # Save the scene
    bpy.ops.wm.save_as_mainfile(filepath="/tmp/educato_character.blend")

if __name__ == "__main__":
    main()