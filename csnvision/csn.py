import bpy
import json
import importlib
import bmesh
import math
import numpy as np
import re
import struct
import traceback
from bpy.types import (
    Operator,
    Menu,
    Panel,
    PropertyGroup,
    UIList,
    AddonPreferences)
from bpy.props import (
    FloatProperty,
    IntProperty,
    BoolProperty,
    PointerProperty,
    EnumProperty,
    StringProperty,
    CollectionProperty,
    IntVectorProperty)
from . import export_scenery
importlib.reload(export_scenery)

DEFAULT_ID = 10
MAX_ARGS = 50
MAX_VICTIMS = 1000
MAX_CAMERAS = 5
MAX_NEIGHBOURS = 16
MAX_WORLD_VERTICES = 4095
MAX_WORLD_TRIANGLES = 2047
MAX_WORLD_QUADS = 2047
MAX_WORLD_TEXREFS = 512
MAX_WORLD_RANGE = 65000


def _float32(value):
    return struct.unpack("f", struct.pack("f", float(value)))[0]


def _consumer_color(color):
    if color is None:
        return 0x808080

    srgb_bytes = []
    for component in color[:3]:
        linear = _float32(np.round(np.float32(component), 3))
        linear = min(1.0, max(0.0, linear))
        if linear <= _float32(0.0031308):
            srgb = _float32(linear * _float32(12.92))
        else:
            exponent = _float32(_float32(1.0) / _float32(2.4))
            powered = _float32(math.pow(linear, exponent))
            srgb = _float32(
                _float32(_float32(1.055) * powered) - _float32(0.055)
            )
        srgb_bytes.append(int(round(_float32(srgb * _float32(255.0)))))

    red, green, blue = srgb_bytes
    return (blue << 16) | (green << 8) | red


def _consumer_uv(uv):
    u = _float32(np.round(np.float32(uv[0]), 3))
    v = _float32(np.round(np.float32(uv[1]), 3))
    v = _float32(1.0 - v)

    while u < 0:
        u = _float32(u + 1.0)
    while u > 1:
        u = _float32(u - 1.0)
    while v < 0:
        v = _float32(v + 1.0)
    while v > 1:
        v = _float32(v - 1.0)

    return _float32(round(abs(u), 4)), _float32(round(abs(v), 4))


def _texture_suffix_int(suffixes, position):
    value = suffixes[position + 1:]
    next_underscore = value.find("_")
    if next_underscore > 0:
        value = value[:next_underscore]
    try:
        return int(value)
    except ValueError:
        return 0


# Mirrors TextureInfo.ParseTextureSuffixes with the C# default setting enabled.
def _texture_material_info(material_name):
    dot = material_name.rfind(".")
    name = material_name[:dot] if dot != -1 else material_name
    underscore = name.find("_")
    cols = rows = 1
    speed = delay = 0

    if underscore == -1:
        return name, cols, rows, delay, speed

    suffixes = name[underscore:]
    first_valid_suffix = -1
    q_position = suffixes.find("q")
    if q_position >= 0 and q_position + 1 < len(suffixes):
        first_valid_suffix = q_position - 1
    m_position = suffixes.find("m")
    if m_position >= 0 and m_position + 1 < len(suffixes):
        first_valid_suffix = m_position - 1
    s_position = suffixes.find("s")
    if s_position >= 0:
        first_valid_suffix = s_position - 1
        speed = _texture_suffix_int(suffixes, s_position)
    d_position = suffixes.find("d")
    if d_position >= 0:
        first_valid_suffix = d_position - 1
        delay = _texture_suffix_int(suffixes, d_position)
    a_position = suffixes.find("a")
    if a_position >= 0:
        first_valid_suffix = a_position - 1
        animation = suffixes[a_position + 1:]
        next_underscore = animation.find("_")
        if next_underscore > 0:
            animation = animation[:next_underscore]
        x_position = animation.find("x")
        if x_position == -1:
            x_position = animation.find("X")
        if x_position > 0:
            try:
                parsed_cols = int(animation[:x_position])
                parsed_rows = int(animation[x_position + 1:])
            except ValueError:
                pass
            else:
                cols, rows = parsed_cols, parsed_rows

    if first_valid_suffix != -1:
        name = name[:underscore + first_valid_suffix]
    return name, cols, rows, delay, speed


def _texture_reference_key(material_name, uvs):
    # BuildRenderMesh keys per world by material instance and scaled face UVs.
    # A new key adds cols * rows WorldTexInfo entries.
    material_id, cols, rows, delay, speed = _texture_material_info(material_name)
    scaled_uvs = []
    for uv in uvs:
        u = _float32(np.round(np.float32(uv[0]), 3))
        v = _float32(np.round(np.float32(uv[1]), 3))
        scaled_u = _float32(cols * u)
        scaled_v = _float32(rows * v)
        flipped_v = _float32(1.0 - scaled_v)
        scaled_uvs.append((struct.pack("f", scaled_u), struct.pack("f", flipped_v)))
    return (material_id, delay, speed, tuple(scaled_uvs)), max(0, cols * rows)


def make_prop_hex_getter(field, mask=0xFFFFFFFF):
    def getter(self):
        value = getattr(self, field) & mask
        return hex(value)
    return getter

def make_prop_hex_setter(field, sign_bit=0x80000000, wrap=0x100000000):
    def setter(self, text):
        try:
            value = int(text, 16)
            if value >= sign_bit:
                value -= wrap
            setattr(self, field, value)
        except ValueError:
            pass
    return setter


class ArbitraryProp(PropertyGroup):
    code: IntProperty(
        name="Code",
        description="Arbitrary property code",
        default=0,
        min=-32768,
        max=32767
    )
    code_hex: StringProperty(
        name="Code",
        description="Arbitrary property code (hex)",
        get=make_prop_hex_getter("code", mask=0xFFFF),
        set=make_prop_hex_setter("code", sign_bit=0x8000, wrap=0x10000)
    )
    name: StringProperty(
        name="Name",
        description="Arbitrary property name",
        default=""
    )
    value: IntProperty(
        name="Value",
        description="Arbitrary property value",
        default=0
    )
    value_hex: StringProperty(
        name="Value",
        description="Arbitrary property value (hex)",
        get=make_prop_hex_getter("value"),
        set=make_prop_hex_setter("value")
    )


class EntityProps(PropertyGroup):
    set_zone: StringProperty(
        name="Zone",
        description="Specify explicit zone name.",
        default=""
    )

    # entity propertirs

    prop_id_enabled: BoolProperty(
        name="ID",
        description="Specify explicit entity ID.",
        default=False
    )
    prop_id: IntProperty(
        name="",
        default=DEFAULT_ID,
        min=DEFAULT_ID,
        max=1023
    )

    prop_type: IntProperty(
        name="Type",
        default=0,
        min=0,
        max=255
    )
    prop_subtype: IntProperty(
        name="Subtype",
        default=0,
        min=0,
        max=255
    )

    prop_elevtype: EnumProperty(
        name="",
        description="Elevator type",
        items=[
            ("-", "-", ""),
            ("send", "Send", ""),
            ("catch", "Catch", ""),
        ],
        default="-"
    )

    prop_marker: BoolProperty(
        name="Marker",
        description="Markers are used as targets for various things in CSNvision, but arent included in the NSF",
        default=False
    )

    prop_path_interpolation: EnumProperty(
        name="",
        description="Path interpolation mode",
        items=[
            ("none", "None", ""),
            ("linear", "Linear", ""),
            ("quadratic", "Quadratic", ""),
            ("inverse_linear", "Inverse Linear", ""),
            ("inverse_quadratic", "Inverse Quadratic", ""),
        ],
        default="none"
    )
    prop_path_interpolation_length: IntProperty(
        name="",
        description="Path interpolation length",
        default=3,
        min=3,
        max=1024
    )
    prop_path_interpolation_tension: FloatProperty(
        name="",
        description="Path interpolation tension",
        default=2,
        min=0.01,
        max=100
    )
    prop_path_interpolation_order: FloatProperty(
        name="",
        description="Path interpolation order",
        default=1,
        min=1,
        max=16
    )

    # Z-Index
    prop_zindex_enabled: BoolProperty(
        name="Z-Index",
        description="Enable z-index property",
        default=False
    )
    prop_zindex: IntProperty(
        name="",
        description="Z-index value",
        default=0
    )

    # DDA
    prop_dda_enabled: BoolProperty(
        name="DDA",
        description="Enable DDA section/count properties",
        default=False
    )
    prop_dda_section: IntProperty(
        name="S",
        description="DDA section",
        default=0
    )
    prop_dda_count: IntProperty(
        name="C",
        description="DDA count",
        default=0
    )

    # C2E override
    prop_c2e_override_pos_target: StringProperty(
        name="",
        description="C2E override position target (leave empty to skip export)",
        default=""
    )
    prop_c2e_override_mult: IntProperty(
        name="",
        description="C2E override multiplier",
        default=100
    )

    # Arbitrary properties
    arbitrary_props: CollectionProperty(
        type=ArbitraryProp,
        name="Arbitrary Properties",
        description="Arbitrary code/name/value properties"
    )
    arbitrary_props_index: IntProperty(
        name="Arbitrary Property Index",
        default=0
    )

    # camera properties
    cam_count: IntProperty(
        name="Instances:",
        description="Set the number of camera elements.\nShould match the number defined by the name.",
        default=0,
        min=0,
        max=MAX_CAMERAS,
        options={'SKIP_SAVE'}
    )
    
    def get_cam_selected(self):
        max_index = max(self.cam_count, 0)
        return min(self.get("cam_selected_raw", 1), max_index)

    def set_cam_selected(self, value):
        max_index = max(self.cam_count, 0)
        self["cam_selected_raw"] = max(1, min(value, max_index))

    cam_selected: IntProperty(
        name="Selected:",
        description="Select which camera instance to edit",
        get=get_cam_selected,
        set=set_cam_selected,
        min = 0,
        max=MAX_CAMERAS,
        options={'SKIP_SAVE'}
    )

def make_camera_hex_getter(index, prop_name):
    def getter(self):
        # Prefer _value_ naming but fall back to plain prop if present
        value_attr = f"{prop_name}_value_{index}"
        if not hasattr(self, value_attr):
            value_attr = f"{prop_name}_{index}"
        value = getattr(self, value_attr)
        value &= 0xFFFFFFFF
        return hex(value)
    return getter

def make_camera_hex_setter(index, prop_name):
    def setter(self, text):
        try:
            value = int(text, 16)
            if value >= 0x80000000:
                value -= 0x100000000
            target_attr = f"{prop_name}_value_{index}"
            if not hasattr(self, target_attr):
                target_attr = f"{prop_name}_{index}"
            setattr(self, target_attr, value)
        except ValueError:
            pass
    return setter

class ArgumentEntry(PropertyGroup):
    value: IntProperty(
        name="Value",
        description="Argument value",
        default=0
    )
    value_hex: StringProperty(
        name="Value",
        description="Argument value (hex)",
        get=make_prop_hex_getter("value"),
        set=make_prop_hex_setter("value")
    )


class VictimEntry(PropertyGroup):
    name: StringProperty(
        name="Victim",
        description="Victim name",
        default=""
    )


class Arguments(PropertyGroup):
    entries: CollectionProperty(
        type=ArgumentEntry,
        name="Arguments",
        description="Entity argument values"
    )
    active_index: IntProperty(
        name="Argument Index",
        default=0
    )


class Victims(PropertyGroup):
    entries: CollectionProperty(
        type=VictimEntry,
        name="Victims",
        description="Victim names"
    )
    active_index: IntProperty(
        name="Victim Index",
        default=0
    )

class NeighbourEntry(PropertyGroup):
    name: StringProperty(
        name="Neighbour",
        description="Explicit neighbour zone name",
        default=""
    )


class ZoneProps(PropertyGroup):
    entries: CollectionProperty(
        type=NeighbourEntry,
        name="Explicit Neighbours",
        description="Explicit neighbour zone names"
    )
    active_index: IntProperty(
        name="Neighbour Index",
        default=0
    )
    excluded_entries: CollectionProperty(
        type=NeighbourEntry,
        name="Excluded Neighbours",
        description="Excluded neighbour zone names"
    )
    excluded_active_index: IntProperty(
        name="Excluded Neighbour Index",
        default=0
    )

class CameraElements(PropertyGroup):
    pass


class PanelToggles(PropertyGroup):
    """Collapse/expand state for the Object Properties panel sections.

    Lives on the WindowManager rather than on entity_props/zone_props so the
    collapsed/expanded state is shared across every object (and isn't saved
    with the file - it's pure UI state).
    """
    arguments_expanded: BoolProperty(
        name="Arguments Expanded",
        default=False,
        options={'SKIP_SAVE'}
    )
    victims_expanded: BoolProperty(
        name="Victims Expanded",
        default=False,
        options={'SKIP_SAVE'}
    )
    arbitrary_props_expanded: BoolProperty(
        name="Arbitrary Properties Expanded",
        default=False,
        options={'SKIP_SAVE'}
    )
    neighbours_expanded: BoolProperty(
        name="Explicit Neighbours Expanded",
        default=False,
        options={'SKIP_SAVE'}
    )
    excluded_neighbours_expanded: BoolProperty(
        name="Excluded Neighbours Expanded",
        default=False,
        options={'SKIP_SAVE'}
    )
    camera_show_hex: BoolProperty(
        name="Show Camera Hex",
        description="Display camera int fields as hex strings when enabled",
        default=False,
        options={'SKIP_SAVE'}
    )


def _update_lod_frag_id(self, context):
    filtered = "".join(char for char in self.lod_frag_id if char.isalphanum())
    if filtered != self.lod_frag_id:
        self.lod_frag_id = filtered


class WorldProps(PropertyGroup):
    skybox: BoolProperty(
        name="Skybox",
        description="Mark this world mesh as a skybox",
        default=False
    )

    texture_group: StringProperty(
        name="TexGr",
        description="Texture group for this world mesh",
        default=""
    )
    
    fill: BoolProperty(
        name="Fill",
        description="Fill this collision shape",
        default = False
    )

    LOD_0: BoolProperty(
        name="LOD 0",
        default=True
    )
    LOD_1: BoolProperty(
        name="LOD 1",
        default=True
    )
    LOD_2: BoolProperty(
        name="LOD 2",
        default=True
    )
    LOD_3: BoolProperty(
        name="LOD 3",
        default=True
    )
    lod_frag_id: StringProperty(
        name="LOD Frag ID",
        default="",
        update=_update_lod_frag_id,
        description="Optional Fragment ID,\n"
                    "if specified & when using mesh LODs rendering in Nvision,\n"
                    "all the parts of the mesh with the same fragment ID are treated as a unit.\n"
                    "Intended use is structures and things with transparency.\n"
                    "Applies to all faces of the object, use with sub-collection grouping.\n"
                    "Only alphanum chars allowed."                    
    )

# Generation

# Camera elements generation
for i in range(MAX_CAMERAS):
    # Mode enum
    CameraElements.__annotations__[f"mode_{i}"] = EnumProperty(
        name="",
        description="In-game camera mode",
        items=[
            ("AUTO", "Auto", ""),
            ("Regular (3D)", "Regular (3D)", ""),
            ("Sidescrolling (2D)", "Sidescrolling (2D)", ""),
            ("VERTICAL", "Vertical", ""),
            ("CUTSCENE", "Cutscene", ""),
        ],
        default="AUTO"
    )
    
    # Panning
    CameraElements.__annotations__[f"Panning_enabled_{i}"] = BoolProperty(
        name="Panning",
        description="Specify override camera panning",
        default=False
    )
    CameraElements.__annotations__[f"Panningx_value_{i}"] = IntProperty(
        name="",
        description="Panning X",
        default=0x40
    )
    CameraElements.__annotations__[f"Panningx_hex_{i}"] = StringProperty(
        name="",
        description="Panning X",
        get=make_camera_hex_getter(i, "Panningx"),
        set=make_camera_hex_setter(i, "Panningx")        
    )
    CameraElements.__annotations__[f"Panningy_value_{i}"] = IntProperty(
        name="",
        description="Panning Y",
        default=0x40
    )
    CameraElements.__annotations__[f"Panningy_hex_{i}"] = StringProperty(
        name="",
        description="Panning Y",
        get=make_camera_hex_getter(i, "Panningy"),
        set=make_camera_hex_setter(i, "Panningy")        
    )
    
    # Wavy
    CameraElements.__annotations__[f"wavy_enabled_{i}"] = BoolProperty(
        name="Wavy FX1",
        description="Enable waviness for FX 1 vertices",
        default=False
    )
    CameraElements.__annotations__[f"fxcontrol1_value_{i}"] = IntProperty(
        name="",
        description="FX Control 1",
        default=0
    )
    CameraElements.__annotations__[f"fxcontrol1_hex_{i}"] = StringProperty(
        name="",
        description="FX Control 1",
        get=make_camera_hex_getter(i, "fxcontrol1"),
        set=make_camera_hex_setter(i, "fxcontrol1")
    )
    CameraElements.__annotations__[f"fxcontrol2_value_{i}"] = IntProperty(
        name="",
        description="FX Control 2",
        default=0x14
    )
    CameraElements.__annotations__[f"fxcontrol2_hex_{i}"] = StringProperty(
        name="",
        description="FX Control 2",
        get=make_camera_hex_getter(i, "fxcontrol2"),
        set=make_camera_hex_setter(i, "fxcontrol2")
    )

    # Water
    CameraElements.__annotations__[f"water_enabled_{i}"] = BoolProperty(
        name="Water",
        description="Enable water target export",
        default=False
    )
    CameraElements.__annotations__[f"water_target_{i}"] = StringProperty(
        name="",
        description="Water target marker name",
        default=""
    )
    
    # Fade FX
    CameraElements.__annotations__[f"fade_fx_enabled_{i}"] = BoolProperty(
        name="Fade FX 1",
        description="Enable fade-in for FX1",
        default=False
    )
    CameraElements.__annotations__[f"glow_fx2_enabled_{i}"] = BoolProperty(
        name="Glow FX 2",
        description="Enable glow for FX2",
        default=False
    )

    # Bonus
    CameraElements.__annotations__[f"bonus_{i}"] = BoolProperty(
        name="Bonus",
        description="Mark this camera as a bonus area",
        default=False
    )

    # Consider 2D
    CameraElements.__annotations__[f"consider_2D_{i}"] = BoolProperty(
        name="Consider 2D",
        description="Consider this camera's zone 2D (needed for some props)",
        default=False
    )
    # Dark setting
    CameraElements.__annotations__[f"dark_{i}"] = EnumProperty(
        name="",
        description="Darkness setting",
        items=[
            ("AUTO", "Auto", ""),
            ("DARK", "Dark", ""),
            ("NOT_DARK", "Not dark", ""),
        ],
        default="AUTO"
    )
    # Cold setting
    CameraElements.__annotations__[f"cold_{i}"] = EnumProperty(
        name="",
        description="Cold setting",
        items=[
            ("AUTO", "Auto", ""),
            ("COLD", "Cold", ""),
            ("NOT_COLD", "Not cold", ""),
        ],
        default="AUTO"
    )
    # Fog distance
    CameraElements.__annotations__[f"fog_distance_enabled_{i}"] = BoolProperty(
        name="Fog Distance",
        description="Specify fog distance",
        default=False
    )
    CameraElements.__annotations__[f"fog_distance_value_{i}"] = IntProperty(
        name="",
        description="Fog distance",
        default=0
    )
    CameraElements.__annotations__[f"fog_distance_hex_{i}"] = StringProperty(
        name="",
        description="Fog distance",
        get=make_camera_hex_getter(i, "fog_distance"),
        set=make_camera_hex_setter(i, "fog_distance")
    )

    # Mirror
    CameraElements.__annotations__[f"mirror_enabled_{i}"] = BoolProperty(
        name="Mirror",
        description="Enable mirror target export",
        default=False
    )
    CameraElements.__annotations__[f"mirror_target_{i}"] = StringProperty(
        name="",
        description="Mirror target marker name",
        default=""
    )
    
    # Music
    CameraElements.__annotations__[f"music_enabled_{i}"] = BoolProperty(
        name="Music",
        description="Enable music track for camera's zone",
        default=False
    )
    CameraElements.__annotations__[f"music_target_{i}"] = StringProperty(
        name="",
        description="Music track id (max 5 chars)",
        default="",
        maxlen=5
    )

    # Stars
    CameraElements.__annotations__[f"stars_enabled_{i}"] = BoolProperty(
        name="Stars",
        description="Enable star effect export",
        default=False
    )
    CameraElements.__annotations__[f"stars_amount_{i}"] = IntProperty(
        name = "",
        description="Star amount",
        default=0x1E8,
        min=0,
        max=65535
    )
    CameraElements.__annotations__[f"stars_amount_hex_{i}"] = StringProperty(
        name="",
        description="Star amount",
        get=make_camera_hex_getter(i, "stars_amount"),
        set=make_camera_hex_setter(i, "stars_amount")
    )
    CameraElements.__annotations__[f"stars_offset_{i}"] = IntProperty(
        name = "",
        description="Star offset",
        default=0x7D0,
        min=-32768,
        max=32767
    )
    CameraElements.__annotations__[f"stars_offset_hex_{i}"] = StringProperty(
        name="",
        description="Star offset",
        get=make_camera_hex_getter(i, "stars_offset"),
        set=make_camera_hex_setter(i, "stars_offset")
    )
    CameraElements.__annotations__[f"stars_zindex_{i}"] = IntProperty(
        name = "",
        description="Star zindex",
        default=0x380,
        min=-32768,
        max=32767
    )
    CameraElements.__annotations__[f"stars_zindex_hex_{i}"] = StringProperty(
        name="",
        description="Star zindex",
        get=make_camera_hex_getter(i, "stars_zindex"),
        set=make_camera_hex_setter(i, "stars_zindex")
    )
    CameraElements.__annotations__[f"stars_distribution_{i}"] = IntProperty(
        name = "",
        description="Star distribution",
        default=2,
        min=0,
        max=65535
    )
    CameraElements.__annotations__[f"stars_distribution_hex_{i}"] = StringProperty(
        name="",
        description="Star distribution",
        get=make_camera_hex_getter(i, "stars_distribution"),
        set=make_camera_hex_setter(i, "stars_distribution")
    )
    
    # Distance
    CameraElements.__annotations__[f"distance_enabled_{i}"] = BoolProperty(
        name="Distance",
        description="Camera-player distance\n(Can be applied separately to the first/last point of a zone-path)",
        default=False
    )
    CameraElements.__annotations__[f"distance_value_{i}"] = IntProperty(
        name="",
        description="Distance",
        default=0x600
    )
    CameraElements.__annotations__[f"distance_hex_{i}"] = StringProperty(
        name="",
        description="Distance",
        get=make_camera_hex_getter(i, "distance"),
        set=make_camera_hex_setter(i, "distance")
    )
    CameraElements.__annotations__[f"distance_distrib_enabled_{i}"] = BoolProperty(
        name="Distance Distrib",
        description="Specify distance distribution",
        default=False
    )
    CameraElements.__annotations__[f"distance_distrib_value_{i}"] = IntProperty(
        name="",
        description="Distance distribution",
        default=0x100,
        min=0
    )
    CameraElements.__annotations__[f"distance_distrib_hex_{i}"] = StringProperty(
        name="",
        description="Distance distribution",
        get=make_camera_hex_getter(i, "distance_distrib"),
        set=make_camera_hex_setter(i, "distance_distrib")
    )
    
    # Spacing
    CameraElements.__annotations__[f"spacing_enabled_{i}"] = BoolProperty(
        name="Spacing",
        description="Point spacing for interpolation",
        default=False
    )
    CameraElements.__annotations__[f"spacing_{i}"] = IntProperty(
        name=f"",
        description="Spacing",
        default=200,
        min=0,
        max=65535
    )
    CameraElements.__annotations__[f"spacing_hex_{i}"] = StringProperty(
        name="",
        description="Spacing",
        get=make_camera_hex_getter(i, "spacing"),
        set=make_camera_hex_setter(i, "spacing"),        
    )
    
    # Interpolate
    CameraElements.__annotations__[f"interpolate_{i}"] = EnumProperty(
        name="",
        description="Specify explicit interpolation setting",
        items=[
            ("AUTO", "Auto", ""),
            ("INTERPOLATE", "Interpolate", ""),
            ("DONT INTERPOLATE", "Don't interpolate", ""),
        ],
        default="AUTO"
    )
    
    CameraElements.__annotations__[f"transition_target_cam_{i}"] = StringProperty(
        name="",
        description="Transition target camera name",
        default=""
    )
    CameraElements.__annotations__[f"transition_type_{i}"] = EnumProperty(
        name="",
        description="Transition type",
        items=[
            ("-", "-", ""),
            ("coll_switch_1E9", "coll_switch_1E9", ""),
            ("coll_switch_229", "coll_switch_229", ""),
            ("coll_split", "coll_split", ""),            
            ("coll_trans", "coll_trans", ""),
            ("elev_switch", "elev_switch", ""),
            ("elev_trans", "elev_trans", ""),
            ("low_prio", "low_prio", ""),
            ("remove_link", "remove_link", ""),
        ],
        default="-"
    )
    CameraElements.__annotations__[f"transition_smooth_{i}"] = BoolProperty(
        name="Smooth",
        description="Enable smooth transition",
        default=False
    )
    
    # Warp in target
    CameraElements.__annotations__[f"warp_in_target_type_{i}"] = EnumProperty(
        name="",
        description="Warp in target mode",
        items=[
            ("-", "-", ""),
            ("warp-in", "Warp-in", ""),
            ("bonus", "Bonus", ""),
            ("bonus warp-in", "Bonus Warp-in", ""),
        ],
        default="-"
    )
    CameraElements.__annotations__[f"warp_in_target_{i}"] = StringProperty(
        name="",
        description="Warp in target marker name",
        default=""
    )

    # Free move
    CameraElements.__annotations__[f"freemove_enabled_{i}"] = BoolProperty(
        name="Free Move",
        description="Enable free move camera properties",
        default=False
    )
    CameraElements.__annotations__[f"amount_value_{i}"] = IntProperty(
        name="",
        description="Freemove amount",
        default=0
        )
    CameraElements.__annotations__[f"amount_hex_{i}"] = StringProperty(
        name="",
        description="Freemove amount",
        get=make_camera_hex_getter(i, "amount"),
        set=make_camera_hex_setter(i, "amount")
    )
    CameraElements.__annotations__[f"max_follow_dist_value_{i}"] = IntProperty(
        name="",
        description="Freemove maxFollowDist",
        default=0
    )
    CameraElements.__annotations__[f"max_follow_dist_hex_{i}"] = StringProperty(
        name="",
        description="Freemove maxFollowDist",
        get=make_camera_hex_getter(i, "max_follow_dist"),
        set=make_camera_hex_setter(i, "max_follow_dist")
    )
    CameraElements.__annotations__[f"follow_strength_value_{i}"] = IntProperty(
        name="",
        description="Freemove followStrength",
        default=0
    )
    CameraElements.__annotations__[f"follow_strength_hex_{i}"] = StringProperty(
        name="",
        description="Freemove followStrength",
        get=make_camera_hex_getter(i, "follow_strength"),
        set=make_camera_hex_setter(i, "follow_strength")
    )

    # Particles
    CameraElements.__annotations__[f"particles_enabled_{i}"] = BoolProperty(
        name="Particles",
        description="Enable particle effect export",
        default=False
    )
    CameraElements.__annotations__[f"particles_amount_{i}"] = IntProperty(
        name="",
        description="Particle amount",
        default=128,
        min=-32768,
        max=32767
    )
    CameraElements.__annotations__[f"particles_amount_hex_{i}"] = StringProperty(
        name="",
        description="Particle amount",
        get=make_camera_hex_getter(i, "particles_amount"),
        set=make_camera_hex_setter(i, "particles_amount")
    )
    CameraElements.__annotations__[f"particles_yoffset_{i}"] = IntProperty(
        name="",
        description="Particle offset",
        default=0,
        min=-32768,
        max=32767
    )
    CameraElements.__annotations__[f"particles_yoffset_hex_{i}"] = StringProperty(
        name="",
        description="Particle offset",
        get=make_camera_hex_getter(i, "particles_yoffset"),
        set=make_camera_hex_setter(i, "particles_yoffset")
    )
    CameraElements.__annotations__[f"particles_velx_{i}"] = IntProperty(
        name="",
        description="Particle velX",
        default=0,
        min=-32768,
        max=32767
    )
    CameraElements.__annotations__[f"particles_velx_hex_{i}"] = StringProperty(
        name="",
        description="particle velX",
        get=make_camera_hex_getter(i, "particles_velx"),
        set=make_camera_hex_setter(i, "particles_velx")
    )
    CameraElements.__annotations__[f"particles_vely_{i}"] = IntProperty(
        name="",
        description="Particle velY",
        default=50,
        min=-32768,
        max=32767
    )
    CameraElements.__annotations__[f"particles_vely_hex_{i}"] = StringProperty(
        name="",
        description="Particle velY",
        get=make_camera_hex_getter(i, "particles_vely"),
        set=make_camera_hex_setter(i, "particles_vely")
    )
    CameraElements.__annotations__[f"particles_velz_{i}"] = IntProperty(
        name="",
        description="Particle velZ",
        default=0,
        min=-32768,
        max=32767
    )
    CameraElements.__annotations__[f"particles_velz_hex_{i}"] = StringProperty(
        name="",
        description="Particle velZ",
        get=make_camera_hex_getter(i, "particles_velz"),
        set=make_camera_hex_setter(i, "particles_velz")
    )

# Panels

class CXF_UL_arbitrary_props(UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        row = layout.row(align=True)
        row.prop(item, "name", text="")
        row.prop(item, "code_hex", text="")        
        row.prop(item, "value_hex", text="")


class CXF_UL_victims(UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        row = layout.row(align=True)
        row.label(text="", icon='USER')
        row.prop(item, "name", text="", emboss=False)


class CXF_UL_arguments(UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        row = layout.row(align=True)
        row.label(text=f"{index}", icon='BLANK1')
        row.prop(item, "value_hex", text="", emboss=False)


class CXF_UL_neighbours(UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        row = layout.row(align=True)
        row.label(text="", icon='MESH_GRID')
        row.prop(item, "name", text="", emboss=False)


class CXF_PT_prop(Panel):
    bl_label = "Entity Properties"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "CSNvision"

    def draw_header(self, context):
        layout = self.layout
        layout.label(icon='PREFERENCES')

    def draw(self, context):
        layout = self.layout
        obj = context.object

        if obj is None or not export_scenery.is_entity(obj):
            return

        props = obj.entity_props

        toggles = context.window_manager.csn_panel_toggles

        # marker
        layout.prop(props, "prop_marker")     
        
        # zone
        layout.prop(props, "set_zone")

        # id
        row = layout.row(align=True)
        row.prop(props, "prop_id_enabled")
        col = row.column()
        col.enabled = props.prop_id_enabled
        col.prop(props, "prop_id")
                
        # type/subtype
        row = layout.row(align=True)
        row.prop(props, "prop_type")
        row.prop(props, "prop_subtype")

        # path interpolation
        row = layout.row(align=True)
        row.label(text="Path Interpolation:")
        row.prop(props, "prop_path_interpolation")

        row = layout.row(align=True)
        row.enabled = props.prop_path_interpolation != "none"
        row.prop(props, "prop_path_interpolation_length")
        row.prop(props, "prop_path_interpolation_tension")
        row.prop(props, "prop_path_interpolation_order")

        # elevator type
        row = layout.row(align=True)
        row.label(text="Elevator type:")
        row.prop(props, "prop_elevtype")

        # Z-Index
        row = layout.row(align=True)
        row.prop(props, "prop_zindex_enabled")
        sub = row.column()
        sub.enabled = props.prop_zindex_enabled
        sub.prop(props, "prop_zindex")

        # DDA
        row = layout.row(align=True)
        row.prop(props, "prop_dda_enabled")
        row.label(text="")
        sub = row.row(align=True)
        sub.enabled = props.prop_dda_enabled
        sub.prop(props, "prop_dda_section")
        sub.prop(props, "prop_dda_count")

        toggles = context.window_manager.csn_panel_toggles

        # Arguments
        box = layout.box()
        header = box.row()
        header.prop(
            toggles, "arguments_expanded",
            icon='TRIA_DOWN' if toggles.arguments_expanded else 'TRIA_RIGHT',
            icon_only=True, emboss=False
        )
        header.label(text=f"Arguments ({len(obj.arguments.entries)})")
        if toggles.arguments_expanded:
            row = box.row()
            row.template_list(
                "CXF_UL_arguments", "",
                obj.arguments, "entries",
                obj.arguments, "active_index",
                rows=3
            )
            col = row.column(align=True)
            col.operator(CXF_OT_argument_add.bl_idname, icon='ADD', text="")
            col.operator(CXF_OT_argument_remove.bl_idname, icon='REMOVE', text="")

        # Victims
        box = layout.box()
        header = box.row()
        header.prop(
            toggles, "victims_expanded",
            icon='TRIA_DOWN' if toggles.victims_expanded else 'TRIA_RIGHT',
            icon_only=True, emboss=False
        )
        header.label(text=f"Victims ({len(obj.victims.entries)})")
        if toggles.victims_expanded:
            row = box.row()
            row.template_list(
                "CXF_UL_victims", "",
                obj.victims, "entries",
                obj.victims, "active_index",
                rows=3
            )
            col = row.column(align=True)
            col.operator(CXF_OT_victim_add.bl_idname, icon='ADD', text="")
            col.operator(CXF_OT_victim_remove.bl_idname, icon='REMOVE', text="")

        # Arbitrary properties
        box = layout.box()
        header = box.row()
        header.prop(
            toggles, "arbitrary_props_expanded",
            icon='TRIA_DOWN' if toggles.arbitrary_props_expanded else 'TRIA_RIGHT',
            icon_only=True, emboss=False
        )
        header.label(text=f"Arbitrary Properties ({len(props.arbitrary_props)})")
        if toggles.arbitrary_props_expanded:
            row = box.row()
            row.template_list(
                "CXF_UL_arbitrary_props", "",
                props, "arbitrary_props",
                props, "arbitrary_props_index",
                rows=3
            )
            col = row.column(align=True)
            col.operator(CXF_OT_arbitrary_prop_add.bl_idname, icon='ADD', text="")
            col.operator(CXF_OT_arbitrary_prop_remove.bl_idname, icon='REMOVE', text="")

        # C2E overrides
        row = layout.row(align=True)
        row.label(text="C2E OvrPos:")
        row.prop(props, "prop_c2e_override_pos_target")        
        row.label(text="C2E Mult:")
        row.prop(props, "prop_c2e_override_mult")

        row = layout.row(align=True)
        row.operator(CXF_OT_copy_props.bl_idname, text="Copy Props")
        row.operator(CXF_OT_paste_props.bl_idname, text="Paste Props")


class CXF_PT_camera(Panel):
    bl_label = "Camera Properties"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "CSNvision"

    def draw_header(self, context):
        layout = self.layout
        layout.label(icon='CAMERA_DATA')

    def draw(self, context):
        layout = self.layout
        obj = context.object

        if obj is None or not export_scenery.is_camera(obj):
            return
        if obj.type == 'CURVE':            
            return

        props = obj.entity_props
        toggles = context.window_manager.csn_panel_toggles

        # camera count
        layout.use_property_split = True
        layout.prop(props, "cam_count")
        layout.use_property_split = False

        # instance selector + copy/paste
        layout.use_property_split = True
        row = layout.row()
        row.prop(props, "cam_selected")
        layout.use_property_split = False

        row = layout.row(align=True)
        row.operator(CXF_OT_copy_cam_props.bl_idname, text="Copy Props")
        row.operator(CXF_OT_paste_cam_props.bl_idname, text="Paste Props")

        # Toggle: show hex or int widgets for camera values
        row = layout.row(align=True)
        row.prop(toggles, "camera_show_hex", text="Show Hex", toggle=True)

        if props.cam_count == 0:
            return
        
        i = props.cam_selected - 1
        show_hex = toggles.camera_show_hex

        box = layout.box()
        col = box.column()        
        try:
            camname = obj.name.split(',')[i].replace(" ", "")
        except:
            camname = f'No {i}-th ID!!'
            
        col.label(text=f"Instance #{i + 1} ({camname})", icon='CAMERA_DATA')

        # Mode
        row = col.row(align=True)
        sub = row.column()
        sub.label(text="Mode:")
        sub = row.column()       
        sub.prop(obj.camera_elements, f"mode_{i}")                        
        op = row.operator("csn.apply_cam_mode", text="", icon='COPYDOWN', emboss=False)
        
        # Distance
        row = col.row(align=True)
        row.prop(obj.camera_elements, f"distance_enabled_{i}")
        sub = row.column()
        sub.enabled = getattr(obj.camera_elements, f"distance_enabled_{i}")
        sub.prop(obj.camera_elements, f"distance_hex_{i}" if show_hex else f"distance_value_{i}")
        op = row.operator("csn.apply_cam_distance", text="", icon='COPYDOWN', emboss=False)

        # distance distrib
        row = col.row(align=True)
        row.prop(obj.camera_elements, f"distance_distrib_enabled_{i}")
        sub = row.column()
        sub.enabled = getattr(obj.camera_elements, f"distance_distrib_enabled_{i}")
        sub.prop(obj.camera_elements, f"distance_distrib_hex_{i}" if show_hex else f"distance_distrib_value_{i}")
        op = row.operator("csn.apply_cam_distance_distrib", text="", icon='COPYDOWN', emboss=False)
        
        # Panning
        row = col.row(align=True)
        split = row.split(factor=0.485)
        split.prop(obj.camera_elements, f"Panning_enabled_{i}")
        sub = split.row(align=True)
        sub.enabled = getattr(obj.camera_elements, f"Panning_enabled_{i}")        
        sub.prop(obj.camera_elements, f"Panningx_hex_{i}" if show_hex else f"Panningx_value_{i}")
        sub.prop(obj.camera_elements, f"Panningy_hex_{i}" if show_hex else f"Panningy_value_{i}")
        op = row.operator("csn.apply_cam_panning", text="", icon='COPYDOWN', emboss=False)
        
        # Interpolate            
        row = col.row(align = True)
        sub = row.column()
        sub.label(text="Interpolation")
        sub = row.column()
        sub.prop(obj.camera_elements, f"interpolate_{i}")            
        op = row.operator("csn.apply_cam_interpolate", text="", icon='COPYDOWN', emboss=False)
        
        # Spacing
        row = col.row(align=True)
        row.prop(obj.camera_elements, f"spacing_enabled_{i}")
        sub = row.column()
        sub.enabled = getattr(obj.camera_elements, f"spacing_enabled_{i}")
        sub.prop(obj.camera_elements, f"spacing_hex_{i}" if show_hex else f"spacing_{i}")
        op = row.operator("csn.apply_cam_spacing", text="", icon='COPYDOWN', emboss=False)
        
        # Fog distance
        row = col.row(align=True)
        row.prop(obj.camera_elements, f"fog_distance_enabled_{i}")
        sub = row.column()
        sub.enabled = getattr(obj.camera_elements, f"fog_distance_enabled_{i}")
        sub.prop(obj.camera_elements, f"fog_distance_hex_{i}" if show_hex else  f"fog_distance_value_{i}")
        op = row.operator("csn.apply_cam_fog_distance", text="", icon='COPYDOWN', emboss=False)
        
        col.separator()
        
        # Transition
        row = col.row(align=True)                                    
        row.label(text="Transition:")                   
        row.prop(obj.camera_elements, f"transition_type_{i}")            
        op = row.operator("csn.apply_cam_transition", text="", icon='COPYDOWN', emboss=False)
        
        split = col.split(factor=0.45)
        split.enabled = getattr(obj.camera_elements, f"transition_type_{i}") != "-"
        split.prop(obj.camera_elements, f"transition_smooth_{i}")
        split.prop(obj.camera_elements, f"transition_target_cam_{i}")
        
        col.separator()
        
        # Warp in target    
        row = col.row(align=True)
        row.label(text="Prop 198 type:")
        row.prop(obj.camera_elements, f"warp_in_target_type_{i}")
        op = row.operator("csn.apply_cam_warp", text="", icon='COPYDOWN', emboss=False)
        
        sub = col.row(align=True)
        warp_type = getattr(obj.camera_elements, f"warp_in_target_type_{i}")
        sub.enabled = warp_type in ("warp-in", "bonus warp-in")
        split = sub.split(factor=0.45)
        split.label(text="Marker:")
        split.prop(obj.camera_elements, f"warp_in_target_{i}")
        
        col.separator()

        # Water
        row = col.row(align=True)
        row.prop(obj.camera_elements, f"water_enabled_{i}")
        sub = row.column()
        sub.enabled = getattr(obj.camera_elements, f"water_enabled_{i}")
        sub.prop(obj.camera_elements, f"water_target_{i}")
        op = row.operator("csn.apply_cam_water", text="", icon='COPYDOWN', emboss=False)

        # Mirror
        row = col.row(align=True)
        row.prop(obj.camera_elements, f"mirror_enabled_{i}")
        sub = row.column()
        sub.enabled = getattr(obj.camera_elements, f"mirror_enabled_{i}")
        sub.prop(obj.camera_elements, f"mirror_target_{i}")
        op = row.operator("csn.apply_cam_mirror", text="", icon='COPYDOWN', emboss=False)

        # Music
        row = col.row(align=True)
        row.prop(obj.camera_elements, f"music_enabled_{i}")
        sub = row.column()
        sub.enabled = getattr(obj.camera_elements, f"music_enabled_{i}")
        sub.prop(obj.camera_elements, f"music_target_{i}")
        op = row.operator("csn.apply_cam_music", text="", icon='COPYDOWN', emboss=False)

        # Wavy
        row = col.row(align=True)
        split = row.split(factor=0.485)
        split.prop(obj.camera_elements, f"wavy_enabled_{i}")
        sub = split.row(align=True)
        sub.enabled = getattr(obj.camera_elements, f"wavy_enabled_{i}")
        sub.prop(obj.camera_elements, f"fxcontrol1_hex_{i}" if show_hex else f"fxcontrol1_value_{i}")
        sub.prop(obj.camera_elements, f"fxcontrol2_hex_{i}" if show_hex else f"fxcontrol2_value_{i}")
        op = row.operator("csn.apply_cam_wavy", text="", icon='COPYDOWN', emboss=False)

        # Fade FX
        row = col.row(align=True)        
        row.prop(obj.camera_elements, f"fade_fx_enabled_{i}")
        op = row.operator("csn.apply_cam_fadefx", text="", icon='COPYDOWN', emboss=False)
        
        # glow fx2
        row = col.row(align=True)
        row.prop(obj.camera_elements, f"glow_fx2_enabled_{i}")
        op = row.operator("csn.apply_cam_glowfx", text="", icon='COPYDOWN', emboss=False)
        
        # Bonus
        row = col.row(align=True)
        row.prop(obj.camera_elements, f"bonus_{i}")
        op = row.operator("csn.apply_cam_bonus", text="", icon='COPYDOWN', emboss=False)
        
        # consider 2D
        row = col.row(align=True)        
        row.prop(obj.camera_elements, f"consider_2D_{i}")
        op = row.operator("csn.apply_cam_consider2d", text="", icon='COPYDOWN', emboss=False)
        
        # dark
        row = col.row(align=True)
        row.label(text="Dark")
        row.prop(obj.camera_elements, f"dark_{i}")
        op = row.operator("csn.apply_cam_dark", text="", icon='COPYDOWN', emboss=False)
        
        # cold
        row = col.row(align=True)
        row.label(text="Cold")
        row.prop(obj.camera_elements, f"cold_{i}")
        op = row.operator("csn.apply_cam_cold", text="", icon='COPYDOWN', emboss=False)

        # Free move
        row = col.row(align=True)
        split = row.split(factor=0.485)
        split.prop(obj.camera_elements, f"freemove_enabled_{i}")
        sub = split.row(align=True)
        sub.enabled = getattr(obj.camera_elements, f"freemove_enabled_{i}")
        sub.prop(obj.camera_elements, f"amount_hex_{i}" if show_hex else f"amount_value_{i}")
        sub.prop(obj.camera_elements, f"max_follow_dist_hex_{i}" if show_hex else f"max_follow_dist_value_{i}")
        sub.prop(obj.camera_elements, f"follow_strength_hex_{i}" if show_hex else f"follow_strength_value_{i}")
        op = row.operator("csn.apply_cam_freemove", text="", icon='COPYDOWN', emboss=False)

        # Particles
        row = col.row(align=True)
        row.prop(obj.camera_elements, f"particles_enabled_{i}")
        sub = row.row(align=True)
        sub.enabled = getattr(obj.camera_elements, f"particles_enabled_{i}")
        sub.prop(obj.camera_elements, f"particles_amount_hex_{i}" if show_hex else f"particles_amount_{i}")
        sub.prop(obj.camera_elements, f"particles_yoffset_hex_{i}" if show_hex else f"particles_yoffset_{i}")
        op = row.operator("csn.apply_cam_particles", text="", icon='COPYDOWN', emboss=False)

        row = col.row(align=True)
        sub = row.row(align=True)
        sub.enabled = getattr(obj.camera_elements, f"particles_enabled_{i}")
        sub.prop(obj.camera_elements, f"particles_velx_hex_{i}" if show_hex else f"particles_velx_{i}")
        sub.prop(obj.camera_elements, f"particles_vely_hex_{i}" if show_hex else f"particles_vely_{i}")
        sub.prop(obj.camera_elements, f"particles_velz_hex_{i}" if show_hex else f"particles_velz_{i}")
             
        # Stars
        row = col.row(align=True)
        row.prop(obj.camera_elements, f"stars_enabled_{i}")
        sub = row.row(align=True)
        sub.enabled = getattr(obj.camera_elements, f"stars_enabled_{i}")
        sub.prop(obj.camera_elements, f"stars_amount_hex_{i}" if show_hex else f"stars_amount_{i}")
        sub.prop(obj.camera_elements, f"stars_offset_hex_{i}" if show_hex else f"stars_offset_{i}")
        op = row.operator("csn.apply_cam_stars", text="", icon='COPYDOWN', emboss=False)
        
        row = col.row(align=True)
        sub = row.row(align = True)
        sub.enabled = getattr(obj.camera_elements, f"stars_enabled_{i}")
        sub.prop(obj.camera_elements, f"stars_zindex_hex_{i}" if show_hex else f"stars_zindex_{i}")
        sub.prop(obj.camera_elements, f"stars_distribution_hex_{i}" if show_hex else f"stars_distribution_{i}")
        

class CXF_PT_zone_properties(Panel):
    bl_label = "Zone Properties"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "CSNvision"

    def draw_header(self, context):
        layout = self.layout
        layout.label(icon='MESH_GRID')

    def draw(self, context):
        layout = self.layout
        obj = context.object

        if obj is None:
            layout.label(text="No object selected")
            return

        if not hasattr(obj, 'zone_props') or not export_scenery.is_zone(obj):
            return

        zone = obj.zone_props
        toggles = context.window_manager.csn_panel_toggles

        box = layout.box()
        header = box.row()
        header.prop(
            toggles, "neighbours_expanded",
            icon='TRIA_DOWN' if toggles.neighbours_expanded else 'TRIA_RIGHT',
            icon_only=True, emboss=False
        )
        header.label(text=f"Explicit Neighbours ({len(zone.entries)})")
        if toggles.neighbours_expanded:
            row = box.row()
            row.template_list(
                "CXF_UL_neighbours", "",
                zone, "entries",
                zone, "active_index",
                rows=3
            )
            col = row.column(align=True)
            col.operator(CXF_OT_neighbour_add.bl_idname, icon='ADD', text="")
            col.operator(CXF_OT_neighbour_remove.bl_idname, icon='REMOVE', text="")

        box = layout.box()
        header = box.row()
        header.prop(
            toggles, "excluded_neighbours_expanded",
            icon='TRIA_DOWN' if toggles.excluded_neighbours_expanded else 'TRIA_RIGHT',
            icon_only=True, emboss=False
        )
        header.label(text=f"Excluded Neighbours ({len(zone.excluded_entries)})")
        if toggles.excluded_neighbours_expanded:
            row = box.row()
            row.template_list(
                "CXF_UL_neighbours", "",
                zone, "excluded_entries",
                zone, "excluded_active_index",
                rows=3
            )
            col = row.column(align=True)
            col.operator(CXF_OT_excluded_neighbour_add.bl_idname, icon='ADD', text="")
            col.operator(CXF_OT_excluded_neighbour_remove.bl_idname, icon='REMOVE', text="")


class CXF_PT_tools(Panel):
    bl_label = "Utilities"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "CSNvision"

    def draw_header(self, context):
        layout = self.layout
        layout.label(icon='MODIFIER')

    def draw(self, context):
        layout = self.layout
        obj = context.object

        layout.operator(CXF_OT_reassing_ids.bl_idname, text="Reassign Entity IDs")
        layout.operator(CXF_OT_migrate_legacy_props.bl_idname, text="Migrate Legacy Props")
        layout.operator(CXF_OT_create_cam_instances.bl_idname, text="Create Cam Instances")
        layout.operator(CXF_OT_autosplit_worlds.bl_idname, text="Smart-Split Selected World")
        layout.operator(CXF_OT_copy_fragment.bl_idname, text="Copy Fragment")

class CXF_PT_export_scenery(Panel):
    bl_label = "Export"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "CSNvision"

    def draw_header(self, context):
        layout = self.layout
        layout.label(icon='EXPORT')

    def draw(self, context):
        layout = self.layout
        obj = context.object

        layout.operator(CXF_OT_export_scenery_json.bl_idname, text="Export")


class CXF_PT_world_properties(Panel):
    bl_label = "World Properties"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "CSNvision"

    def draw_header(self, context):
        layout = self.layout
        layout.label(icon='WORLD')

    def draw(self, context):
        layout = self.layout
        obj = context.object

        if obj is None:
            layout.label(text="No object selected")
            return

        is_world = export_scenery.is_world(obj)
        is_coll = export_scenery.is_collision(obj)

        # only show for world meshes
        if not hasattr(obj, 'world_props') or (not is_world and not is_coll):
            return

        row = layout.row()
        row.enabled = is_world
        row.prop(obj.world_props, "texture_group")
        
        row = layout.row()
        row.enabled = is_world
        row.prop(obj.world_props, "skybox")
        
        row = layout.row()
        row.enabled = is_coll
        row.prop(obj.world_props, "fill")

        row = layout.row(align=True)
        row.enabled = is_world
        row.label(text="LOD:")
        for i in range(4):
            row.prop(obj.world_props, f"LOD_{i}", text=str(i))

        row = layout.row()
        row.enabled = is_world
        row.prop(obj.world_props, "lod_frag_id")

# Execute

LEGACY_VICTIM_PREFIX = "victim_"
LEGACY_ARGUMENT_PREFIX = "value_"
LEGACY_NEIGHBOUR_PREFIX = "explicit_neighbour_"
LEGACY_VICTIM_COUNT_KEY = "prop_victim_count"
LEGACY_ARGUMENT_COUNT_KEY = "prop_arg_count"
LEGACY_NEIGHBOUR_COUNT_KEY = "explicit_neighbour_count"

def _legacy_indices(struct, prefix):
    """Indices of present 'prefixN' orphaned custom properties on struct."""
    return [
        int(k[len(prefix):])
        for k in struct.keys()
        if k.startswith(prefix) and k[len(prefix):].isdigit()
    ]

def migrate_legacy_entity(obj):
    migrated = False
    entity_props = obj.entity_props if hasattr(obj, "entity_props") else None

    if hasattr(obj, "victims"):
        victims = obj.victims
        if len(victims.entries) == 0:
            indices = _legacy_indices(victims, LEGACY_VICTIM_PREFIX)
            legacy_count = None
            if entity_props is not None and LEGACY_VICTIM_COUNT_KEY in entity_props.keys():
                legacy_count = entity_props[LEGACY_VICTIM_COUNT_KEY]

            if indices or legacy_count is not None:
                count = max([legacy_count or 0] + [i + 1 for i in indices])
                for i in range(count):
                    key = f"{LEGACY_VICTIM_PREFIX}{i}"
                    value = victims.get(key, "")
                    if value:
                        entry = victims.entries.add()
                        entry.name = value

                for i in indices:
                    del victims[f"{LEGACY_VICTIM_PREFIX}{i}"]
                if entity_props is not None and LEGACY_VICTIM_COUNT_KEY in entity_props.keys():
                    del entity_props[LEGACY_VICTIM_COUNT_KEY]
                migrated = True

    if hasattr(obj, "arguments"):
        arguments = obj.arguments
        if len(arguments.entries) == 0:
            indices = _legacy_indices(arguments, LEGACY_ARGUMENT_PREFIX)
            legacy_count = None
            if entity_props is not None and LEGACY_ARGUMENT_COUNT_KEY in entity_props.keys():
                legacy_count = entity_props[LEGACY_ARGUMENT_COUNT_KEY]

            if indices or legacy_count is not None:
                count = max([legacy_count or 0] + [i + 1 for i in indices])
                for i in range(count):
                    key = f"{LEGACY_ARGUMENT_PREFIX}{i}"
                    value = arguments.get(key, 0)
                    entry = arguments.entries.add()
                    entry.value = value

                for i in indices:
                    del arguments[f"{LEGACY_ARGUMENT_PREFIX}{i}"]
                if entity_props is not None and LEGACY_ARGUMENT_COUNT_KEY in entity_props.keys():
                    del entity_props[LEGACY_ARGUMENT_COUNT_KEY]
                migrated = True

    if hasattr(obj, "zone_props"):
        zone = obj.zone_props
        if LEGACY_NEIGHBOUR_COUNT_KEY in zone.keys():
            legacy_count = zone[LEGACY_NEIGHBOUR_COUNT_KEY]
            del zone[LEGACY_NEIGHBOUR_COUNT_KEY]
            migrated = True
        else:
            legacy_count = None

        if len(zone.entries) == 0:
            indices = _legacy_indices(zone, LEGACY_NEIGHBOUR_PREFIX)
            if indices or legacy_count is not None:
                count = max([legacy_count or 0] + [i + 1 for i in indices])
                for i in range(count):
                    key = f"{LEGACY_NEIGHBOUR_PREFIX}{i}"
                    value = zone.get(key, "")
                    if value:
                        entry = zone.entries.add()
                        entry.name = value

                for i in indices:
                    del zone[f"{LEGACY_NEIGHBOUR_PREFIX}{i}"]
                migrated = True

    return migrated


class CXF_OT_migrate_legacy_props(Operator):
    """migrate old props"""
    bl_idname = "object.migrate_legacy_props"
    bl_label = "Migrate Legacy Victims/Arguments/Neighbours"

    def execute(self, context):
        migrated_objects = 0
        failed_objects = 0
        for obj in bpy.data.objects:
            try:
                if migrate_legacy_entity(obj):
                    migrated_objects += 1
            except Exception as e:
                failed_objects += 1
                print(f"[csn] Legacy migration failed for '{obj.name}': {e}")

        if migrated_objects:
            self.report({'INFO'}, f"Migrated legacy data on {migrated_objects} object(s)")
        else:
            self.report({'INFO'}, "No legacy victim/argument data found")

        if failed_objects:
            self.report({'WARNING'}, f"{failed_objects} object(s) failed to migrate, see console")

        return {'FINISHED'}


class CXF_OT_reassing_ids(Operator):
    """Reassign entity IDs, only objects with IDs enabled will be affected"""
    bl_idname = "object.reassign_ids"
    bl_label = "Ressign IDs"

    def execute(self, context):
        scene = context.scene

        # reset id
        scene.next_entity_id = DEFAULT_ID

        objects = sorted(
            [
                obj for obj in bpy.data.objects
                if (
                    export_scenery.is_entity(obj)
                    and obj.entity_props.prop_id_enabled
                )
            ],
            key=lambda o: (
                o.matrix_world.translation.x,
                o.matrix_world.translation.y,
                o.matrix_world.translation.z
            )
        )

        if len(objects) == 0:
            self.report({'WARNING'}, "No objects to process")
            return {'CANCELLED'}

        # reassign IDs
        for obj in objects:
            obj.entity_props.prop_id = scene.next_entity_id
            scene.next_entity_id += 1

        self.report({'INFO'}, "Reassigned entity IDs")
        return {'FINISHED'}

class CXF_OT_copy_props(Operator):
    """Copy properties from the active entity"""
    bl_idname = "object.copy_props"
    bl_label = "Copy Properties"

    def execute(self, context):
        if context.object is None:
            self.report({'WARNING'}, "No objects to process")
            return {'CANCELLED'}

        props = context.object.entity_props

        data = {
            "zone": props.set_zone,
            "id": props.prop_id if props.prop_id_enabled else None,
            "type": props.prop_type,
            "subtype": props.prop_subtype,
            "elevtype": props.prop_elevtype,
            "marker": props.prop_marker,
            "path_interpolation": props.prop_path_interpolation,
            "path_interpolation_length": props.prop_path_interpolation_length,
            "path_interpolation_tension": props.prop_path_interpolation_tension,
            "path_interpolation_order": props.prop_path_interpolation_order,
            "victims": [
                entry.name
                for entry in context.object.victims.entries
            ],
            "arguments": [
                entry.value & 0xFFFFFFFF
                for entry in context.object.arguments.entries
            ],
            "arbitrary_props": [
                {
                    "code": item.code,
                    "name": item.name,
                    "value": item.value & 0xFFFFFFFF
                }
                for item in props.arbitrary_props
            ],
        }

        context.window_manager.clipboard = json.dumps(data, indent=2)

        self.report({'INFO'}, "Properties copied")
        return {'FINISHED'}

class CXF_OT_paste_props(Operator):
    """Paste properties to selected objects"""
    bl_idname = "object.paste_props"
    bl_label = "Paste Properties"

    def execute(self, context):
        if context.object is None:
            self.report({'WARNING'}, "No objects to process")
            return {'CANCELLED'}

        for obj in context.selected_objects:
            props = obj.entity_props

            try:
                data = json.loads(context.window_manager.clipboard)

                props.prop_name = data.get("name", "")

                ent_id = data.get("id", None)
                props.prop_id_enabled = ent_id is not None
                props.prop_id = ent_id if ent_id is not None else DEFAULT_ID

                props.prop_type = data.get("type", 0)
                props.prop_subtype = data.get("subtype", 0)
                props.prop_elevtype = data.get("elevtype", "-")
                props.prop_marker = data.get("marker", False)
                props.prop_path_interpolation = data.get("path_interpolation", "none")
                props.prop_path_interpolation_length = data.get("path_interpolation_length", 3)
                props.prop_path_interpolation_tension = data.get("path_interpolation_tension", 0.01)
                props.prop_path_interpolation_order = data.get("path_interpolation_order", 1)

                victims = data.get("victims", [])
                obj.victims.entries.clear()
                for value in victims[:MAX_VICTIMS]:
                    entry = obj.victims.entries.add()
                    entry.name = value
                obj.victims.active_index = max(0, len(obj.victims.entries) - 1)

                args = data.get("arguments", [])
                obj.arguments.entries.clear()
                for value in args[:MAX_ARGS]:
                    # uint32 -> int32
                    if value >= 0x80000000:
                        value -= 0x100000000

                    entry = obj.arguments.entries.add()
                    entry.value = value
                obj.arguments.active_index = max(0, len(obj.arguments.entries) - 1)

                props.set_zone = data.get("zone", "")

                props.arbitrary_props.clear()
                for entry in data.get("arbitrary_props", []):
                    item = props.arbitrary_props.add()
                    item.code = entry.get("code", 0)
                    item.name = entry.get("name", "")

                    value = entry.get("value", 0)
                    # uint32 -> int32
                    if value >= 0x80000000:
                        value -= 0x100000000
                    item.value = value

            except Exception as e:
                self.report({'ERROR'}, str(e))
                return {'CANCELLED'}

        self.report({'INFO'}, "Properties pasted")
        return {'FINISHED'}


class CXF_OT_arbitrary_prop_add(Operator):
    """Add a new arbitrary property to the active entity"""
    bl_idname = "object.arbitrary_prop_add"
    bl_label = "Add Arbitrary Property"

    def execute(self, context):
        obj = context.object
        if obj is None:
            self.report({'WARNING'}, "No object selected")
            return {'CANCELLED'}

        props = obj.entity_props
        item = props.arbitrary_props.add()
        item.code = 0
        item.name = ""
        item.value = 0
        props.arbitrary_props_index = len(props.arbitrary_props) - 1
        return {'FINISHED'}


class CXF_OT_arbitrary_prop_remove(Operator):
    """Remove the selected arbitrary property from the active entity"""
    bl_idname = "object.arbitrary_prop_remove"
    bl_label = "Remove Arbitrary Property"

    def execute(self, context):
        obj = context.object
        if obj is None:
            self.report({'WARNING'}, "No object selected")
            return {'CANCELLED'}

        props = obj.entity_props
        index = props.arbitrary_props_index

        if 0 <= index < len(props.arbitrary_props):
            props.arbitrary_props.remove(index)
            props.arbitrary_props_index = min(max(0, index - 1), len(props.arbitrary_props) - 1)

        return {'FINISHED'}


class CXF_OT_victim_add(Operator):
    """Add a new victim to the active entity"""
    bl_idname = "object.victim_add"
    bl_label = "Add Victim"

    def execute(self, context):
        obj = context.object
        if obj is None:
            self.report({'WARNING'}, "No object selected")
            return {'CANCELLED'}

        entries = obj.victims.entries
        if len(entries) >= MAX_VICTIMS:
            self.report({'WARNING'}, f"Maximum of {MAX_VICTIMS} victims reached")
            return {'CANCELLED'}

        entries.add()
        obj.victims.active_index = len(entries) - 1
        return {'FINISHED'}


class CXF_OT_victim_remove(Operator):
    """Remove the selected victim from the active entity"""
    bl_idname = "object.victim_remove"
    bl_label = "Remove Victim"

    def execute(self, context):
        obj = context.object
        if obj is None:
            self.report({'WARNING'}, "No object selected")
            return {'CANCELLED'}

        entries = obj.victims.entries
        index = obj.victims.active_index

        if 0 <= index < len(entries):
            entries.remove(index)
            obj.victims.active_index = min(max(0, index - 1), len(entries) - 1)

        return {'FINISHED'}


class CXF_OT_argument_add(Operator):
    """Add a new argument to the active entity"""
    bl_idname = "object.argument_add"
    bl_label = "Add Argument"

    def execute(self, context):
        obj = context.object
        if obj is None:
            self.report({'WARNING'}, "No object selected")
            return {'CANCELLED'}

        entries = obj.arguments.entries
        if len(entries) >= MAX_ARGS:
            self.report({'WARNING'}, f"Maximum of {MAX_ARGS} arguments reached")
            return {'CANCELLED'}

        entries.add()
        obj.arguments.active_index = len(entries) - 1
        return {'FINISHED'}


class CXF_OT_argument_remove(Operator):
    """Remove the selected argument from the active entity"""
    bl_idname = "object.argument_remove"
    bl_label = "Remove Argument"

    def execute(self, context):
        obj = context.object
        if obj is None:
            self.report({'WARNING'}, "No object selected")
            return {'CANCELLED'}

        entries = obj.arguments.entries
        index = obj.arguments.active_index

        if 0 <= index < len(entries):
            entries.remove(index)
            obj.arguments.active_index = min(max(0, index - 1), len(entries) - 1)

        return {'FINISHED'}


class CXF_OT_neighbour_add(Operator):
    """Add a new explicit neighbour to the active zone"""
    bl_idname = "object.neighbour_add"
    bl_label = "Add Explicit Neighbour"

    def execute(self, context):
        obj = context.object
        if obj is None:
            self.report({'WARNING'}, "No object selected")
            return {'CANCELLED'}

        entries = obj.zone_props.entries
        if len(entries) >= MAX_NEIGHBOURS:
            self.report({'WARNING'}, f"Maximum of {MAX_NEIGHBOURS} explicit neighbours reached")
            return {'CANCELLED'}

        entries.add()
        obj.zone_props.active_index = len(entries) - 1
        return {'FINISHED'}


class CXF_OT_neighbour_remove(Operator):
    """Remove the selected explicit neighbour from the active zone"""
    bl_idname = "object.neighbour_remove"
    bl_label = "Remove Explicit Neighbour"

    def execute(self, context):
        obj = context.object
        if obj is None:
            self.report({'WARNING'}, "No object selected")
            return {'CANCELLED'}

        entries = obj.zone_props.entries
        index = obj.zone_props.active_index

        if 0 <= index < len(entries):
            entries.remove(index)
            obj.zone_props.active_index = min(max(0, index - 1), len(entries) - 1)

        return {'FINISHED'}


class CXF_OT_excluded_neighbour_add(Operator):
    """Add a new excluded neighbour to the active zone"""
    bl_idname = "object.excluded_neighbour_add"
    bl_label = "Add Excluded Neighbour"

    def execute(self, context):
        obj = context.object
        if obj is None:
            self.report({'WARNING'}, "No object selected")
            return {'CANCELLED'}

        entries = obj.zone_props.excluded_entries
        if len(entries) >= MAX_NEIGHBOURS:
            self.report({'WARNING'}, f"Maximum of {MAX_NEIGHBOURS} excluded neighbours reached")
            return {'CANCELLED'}

        entries.add()
        obj.zone_props.excluded_active_index = len(entries) - 1
        return {'FINISHED'}


class CXF_OT_excluded_neighbour_remove(Operator):
    """Remove the selected excluded neighbour from the active zone"""
    bl_idname = "object.excluded_neighbour_remove"
    bl_label = "Remove Excluded Neighbour"

    def execute(self, context):
        obj = context.object
        if obj is None:
            self.report({'WARNING'}, "No object selected")
            return {'CANCELLED'}

        entries = obj.zone_props.excluded_entries
        index = obj.zone_props.excluded_active_index

        if 0 <= index < len(entries):
            entries.remove(index)
            obj.zone_props.excluded_active_index = min(max(0, index - 1), len(entries) - 1)

        return {'FINISHED'}


class CXF_OT_copy_cam_props(Operator):
    """Copy camera properties from the currently selected instance"""
    bl_idname = "object.copy_cam_props"
    bl_label = "Copy Camera Instance"

    def execute(self, context):
        obj = context.object
        if obj is None:
            self.report({'WARNING'}, "No object selected")
            return {'CANCELLED'}

        props = obj.entity_props
        i = props.cam_selected - 1
        cam = obj.camera_elements

        data = {
            "cam_props": {
                "mode":                  getattr(cam, f"mode_{i}"),
                "panning_enabled":       getattr(cam, f"Panning_enabled_{i}"),
                "panningx":              getattr(cam, f"Panningx_value_{i}") & 0xFFFFFFFF,
                "panningy":              getattr(cam, f"Panningy_value_{i}") & 0xFFFFFFFF,
                "distance_enabled":      getattr(cam, f"distance_enabled_{i}"),
                "distance":              getattr(cam, f"distance_value_{i}") & 0xFFFFFFFF,
                "distance_distrib_enabled": getattr(cam, f"distance_distrib_enabled_{i}"),
                "distance_distrib":      getattr(cam, f"distance_distrib_value_{i}") & 0xFFFFFFFF,
                "spacing_enabled":       getattr(cam, f"spacing_enabled_{i}"),
                "spacing":               getattr(cam, f"spacing_{i}"),
                "fog_distance_enabled":  getattr(cam, f"fog_distance_enabled_{i}"),
                "fog_distance":          getattr(cam, f"fog_distance_value_{i}") & 0xFFFFFFFF,
                "water_enabled":         getattr(cam, f"water_enabled_{i}"),
                "water_target":          getattr(cam, f"water_target_{i}"),
                "mirror_enabled":        getattr(cam, f"mirror_enabled_{i}"),
                "mirror_target":         getattr(cam, f"mirror_target_{i}"),
                "music_enabled":         getattr(cam, f"music_enabled_{i}"),
                "music_target":          getattr(cam, f"music_target_{i}"),
                "wavy_enabled":          getattr(cam, f"wavy_enabled_{i}"),
                "fxcontrol1":            getattr(cam, f"fxcontrol1_value_{i}") & 0xFFFFFFFF,
                "fxcontrol2":            getattr(cam, f"fxcontrol2_value_{i}") & 0xFFFFFFFF,
                "fade_fx_enabled":       getattr(cam, f"fade_fx_enabled_{i}"),
                "glow_fx2_enabled":      getattr(cam, f"glow_fx2_enabled_{i}"),
                "bonus":                 getattr(cam, f"bonus_{i}"),
                "consider_2D":           getattr(cam, f"consider_2D_{i}"),
                "dark":                  getattr(cam, f"dark_{i}"),
                "cold":                  getattr(cam, f"cold_{i}"),
                "interpolate":           getattr(cam, f"interpolate_{i}"),
                "transition_type":       getattr(cam, f"transition_type_{i}"),
                "transition_target_cam": getattr(cam, f"transition_target_cam_{i}"),
                "warp_in_target_type":   getattr(cam, f"warp_in_target_type_{i}"),
                "warp_in_target":        getattr(cam, f"warp_in_target_{i}"),
                "freemove_enabled":      getattr(cam, f"freemove_enabled_{i}"),
                "amount":                getattr(cam, f"amount_value_{i}") & 0xFFFFFFFF,
                "max_follow_dist":       getattr(cam, f"max_follow_dist_value_{i}") & 0xFFFFFFFF,
                "follow_strength":       getattr(cam, f"follow_strength_value_{i}") & 0xFFFFFFFF,
                "particles_enabled":     getattr(cam, f"particles_enabled_{i}"),
                "particles_amount":      getattr(cam, f"particles_amount_{i}") & 0xFFFFFFFF,
                "particles_yoffset":     getattr(cam, f"particles_yoffset_{i}") & 0xFFFFFFFF,
                "particles_velx":        getattr(cam, f"particles_velx_{i}") & 0xFFFFFFFF,
                "particles_vely":        getattr(cam, f"particles_vely_{i}") & 0xFFFFFFFF,
                "particles_velz":        getattr(cam, f"particles_velz_{i}") & 0xFFFFFFFF,
            }
        }

        context.window_manager.clipboard = json.dumps(data, indent=2)
        self.report({'INFO'}, f"Camera instance #{i + 1} copied")
        return {'FINISHED'}


class CXF_OT_apply_cam_property(Operator):
    """Apply a named set of camera attributes from the active instance to all selected cameras/instances"""
    bl_idname = "csn.apply_cam_property"
    bl_label = "Apply camera property to all selected camera objects/instances"

    attrs: StringProperty(
        name="Attributes",
        description="Comma-separated list of camera element attribute base names to copy (without trailing _index)",
        default=""
    )

    def execute(self, context):
        src = context.object
        if src is None or not export_scenery.is_camera(src):
            self.report({'WARNING'}, "No source camera selected")
            return {'CANCELLED'}

        src_props = src.entity_props
        src_index = src_props.cam_selected - 1
        if src_props.cam_count == 0:
            self.report({'WARNING'}, "Source camera has no instances")
            return {'CANCELLED'}

        attrs = [a.strip() for a in self.attrs.split(',') if a.strip()]
        modified_objs = set()
        modified_instances = 0

        for obj in context.selected_objects:
            if not export_scenery.is_camera(obj):
                continue
            cam_count = obj.entity_props.cam_count
            if cam_count == 0:
                continue

            any_modified_for_obj = False
            for j in range(cam_count):
                instance_modified = False
                for a in attrs:
                    src_name = f"{a}_{src_index}"
                    tgt_name = f"{a}_{j}"
                    if not hasattr(src.camera_elements, src_name) or not hasattr(obj.camera_elements, tgt_name):
                        continue
                    try:
                        src_val = getattr(src.camera_elements, src_name)
                        tgt_val = getattr(obj.camera_elements, tgt_name)
                    except Exception:
                        continue

                    # Only set and count if value would change
                    if src_val != tgt_val:
                        try:
                            setattr(obj.camera_elements, tgt_name, src_val)
                            instance_modified = True
                        except Exception:
                            continue

                if instance_modified:
                    modified_instances += 1
                    any_modified_for_obj = True

            if any_modified_for_obj:
                modified_objs.add(obj.name)

        self.report({'INFO'}, f"Applied property to {len(modified_objs)} cameras ({modified_instances} instances)")
        return {'FINISHED'}


_APPLY_WRAPPERS = [
    ("mode", "mode"),
    ("distance", "distance_enabled,distance_hex,distance_value"),
    ("distance_distrib", "distance_distrib_enabled,distance_distrib_hex,distance_distrib_value"),
    ("panning", "Panning_enabled,Panningx_value,Panningx_hex,Panningy_value,Panningy_hex"),
    ("interpolate", "interpolate"),
    ("spacing", "spacing_enabled,spacing,spacing_hex"),
    ("fog_distance", "fog_distance_enabled,fog_distance_hex,fog_distance_value"),
    ("transition", "transition_type,transition_smooth,transition_target_cam"),
    ("warp", "warp_in_target_type,warp_in_target"),
    ("water", "water_enabled,water_target"),
    ("mirror", "mirror_enabled,mirror_target"),
    ("music", "music_enabled,music_target"),
    ("wavy", "wavy_enabled,fxcontrol1_value,fxcontrol1_hex,fxcontrol2_value,fxcontrol2_hex"),
    ("fadefx", "fade_fx_enabled"),
    ("glowfx", "glow_fx2_enabled"),
    ("bonus", "bonus"),
    ("consider2d", "consider_2D"),
    ("dark", "dark"),
    ("cold", "cold"),
    ("freemove", "freemove_enabled,amount_value,amount_hex,max_follow_dist_value,max_follow_dist_hex,follow_strength_value,follow_strength_hex"),
    ("particles", "particles_enabled,particles_amount,particles_amount_hex,particles_yoffset,particles_yoffset_hex,particles_velx,particles_velx_hex,particles_vely,particles_vely_hex,particles_velz,particles_velz_hex"),
    ("stars", "stars_enabled,stars_amount,stars_amount_hex,stars_offset,stars_offset_hex,stars_zindex,stars_zindex_hex,stars_distribution,stars_distribution_hex"),
]

APPLY_OPERATOR_CLASSES = []
for key, attrs in _APPLY_WRAPPERS:
    bl_id = f"csn.apply_cam_{key}"
    cls_name = f"CXF_OT_apply_cam_{key}"
    bl_desc = f"Apply: {attrs}"

    def make_exec(attrs_str):
        def execute(self, context):
            try:
                # Call the generic operator and pass the attrs string
                res = bpy.ops.csn.apply_cam_property('INVOKE_DEFAULT', attrs=attrs_str)
                # bpy.ops returns a set-like result; translate to operator return
                if isinstance(res, set):
                    return res
            except Exception:
                pass
            return {'FINISHED'}
        return execute

    NewOp = type(cls_name, (Operator,), {
        'bl_idname': bl_id,
        'bl_label': "Apply camera property to all selected camera objects/instances",
        'bl_description': bl_desc,
        'execute': make_exec(attrs)
    })
    APPLY_OPERATOR_CLASSES.append(NewOp)
    APPLY_OPERATOR_CLASSES[-1].__name__ = cls_name
    globals()[cls_name] = APPLY_OPERATOR_CLASSES[-1]


class CXF_OT_paste_cam_props(Operator):
    """Paste camera properties to the all property instances on all selected objects"""
    bl_idname = "object.paste_cam_props"
    bl_label = "Paste Camera Instance"

    def execute(self, context):
        obj = context.object
        if obj is None:
            self.report({'WARNING'}, "No object selected")
            return {'CANCELLED'}

        try:
            data = json.loads(context.window_manager.clipboard)
        except Exception as e:
            self.report({'ERROR'}, f"Invalid clipboard data: {e}")
            return {'CANCELLED'}

        if "cam_props" not in data:
            self.report({'ERROR'}, "Clipboard does not contain camera properties")
            return {'CANCELLED'}

        cp = data["cam_props"]

        def uint32_to_int32(v):
            return v - 0x100000000 if v >= 0x80000000 else v

        for target_obj in context.selected_objects:
            cam_count = target_obj.entity_props.cam_count
            for i in range(cam_count):
                cam = target_obj.camera_elements

                try:
                    setattr(cam, f"mode_{i}",                  cp.get("mode", "AUTO"))
                    setattr(cam, f"Panning_enabled_{i}",       cp.get("panning_enabled", False))
                    setattr(cam, f"Panningx_value_{i}",        uint32_to_int32(cp.get("panningx", 0x40)))
                    setattr(cam, f"Panningy_value_{i}",        uint32_to_int32(cp.get("panningy", 0x40)))
                    setattr(cam, f"distance_enabled_{i}",      cp.get("distance_enabled", False))
                    setattr(cam, f"distance_value_{i}",        uint32_to_int32(cp.get("distance", 0x600)))
                    setattr(cam, f"distance_distrib_enabled_{i}", cp.get("distance_distrib_enabled", False))
                    setattr(cam, f"distance_distrib_value_{i}", max(0, uint32_to_int32(cp.get("distance_distrib", 0))))
                    setattr(cam, f"spacing_enabled_{i}",       cp.get("spacing_enabled", False))
                    setattr(cam, f"spacing_{i}",               cp.get("spacing", 200))
                    setattr(cam, f"fog_distance_enabled_{i}",  cp.get("fog_distance_enabled", False))
                    setattr(cam, f"fog_distance_value_{i}",    uint32_to_int32(cp.get("fog_distance", 0)))
                    setattr(cam, f"water_enabled_{i}",         cp.get("water_enabled", False))
                    setattr(cam, f"water_target_{i}",          cp.get("water_target", ""))
                    setattr(cam, f"mirror_enabled_{i}",        cp.get("mirror_enabled", False))
                    setattr(cam, f"mirror_target_{i}",         cp.get("mirror_target", ""))
                    setattr(cam, f"music_enabled_{i}",         cp.get("music_enabled", False))
                    setattr(cam, f"music_target_{i}",          cp.get("music_target", ""))
                    setattr(cam, f"wavy_enabled_{i}",          cp.get("wavy_enabled", False))
                    setattr(cam, f"fxcontrol1_value_{i}",      uint32_to_int32(cp.get("fxcontrol1", 0)))
                    setattr(cam, f"fxcontrol2_value_{i}",      uint32_to_int32(cp.get("fxcontrol2", 0x14)))
                    setattr(cam, f"fade_fx_enabled_{i}",       cp.get("fade_fx_enabled", False))
                    setattr(cam, f"glow_fx2_enabled_{i}",      cp.get("glow_fx2_enabled", False))
                    setattr(cam, f"bonus_{i}",                 cp.get("bonus", False))
                    setattr(cam, f"consider_2D_{i}",           cp.get("consider_2D", False))
                    setattr(cam, f"dark_{i}",                  cp.get("dark", "AUTO"))
                    setattr(cam, f"cold_{i}",                  cp.get("cold", "AUTO"))
                    setattr(cam, f"interpolate_{i}",           cp.get("interpolate", "AUTO"))
                    setattr(cam, f"transition_type_{i}",       cp.get("transition_type", "-"))
                    setattr(cam, f"transition_target_cam_{i}", cp.get("transition_target_cam", ""))
                    setattr(cam, f"warp_in_target_type_{i}",   cp.get("warp_in_target_type", "-"))
                    setattr(cam, f"warp_in_target_{i}",        cp.get("warp_in_target", ""))
                    setattr(cam, f"freemove_enabled_{i}",      cp.get("freemove_enabled", False))
                    setattr(cam, f"amount_value_{i}",          uint32_to_int32(cp.get("amount", 0)))
                    setattr(cam, f"max_follow_dist_value_{i}", uint32_to_int32(cp.get("max_follow_dist", 0)))
                    setattr(cam, f"follow_strength_value_{i}", uint32_to_int32(cp.get("follow_strength", 0)))
                    setattr(cam, f"particles_enabled_{i}",     cp.get("particles_enabled", False))
                    setattr(cam, f"particles_amount_{i}",      uint32_to_int32(cp.get("particles_amount", 0)))
                    setattr(cam, f"particles_yoffset_{i}",     uint32_to_int32(cp.get("particles_yoffset", 0)))
                    setattr(cam, f"particles_velx_{i}",        uint32_to_int32(cp.get("particles_velx", 0)))
                    setattr(cam, f"particles_vely_{i}",        uint32_to_int32(cp.get("particles_vely", 0)))
                    setattr(cam, f"particles_velz_{i}",        uint32_to_int32(cp.get("particles_velz", 0)))
                except Exception as e:
                    self.report({'ERROR'}, str(e))
                    return {'CANCELLED'}

        self.report({'INFO'}, "Camera instance pasted")
        return {'FINISHED'}


class CXF_OT_export_scenery_json(Operator):
    """Export objects data to JSON"""
    bl_idname = "object.export"
    bl_label = "Export"

    def execute(self, context):
        export_scenery.export_scene(context)

        self.report({'INFO'}, "Export complete")
        return {'FINISHED'}


class CXF_OT_create_cam_instances(Operator):
    """Set camera instance counts from comma-delimited identifiers in object names"""
    bl_idname = "csn.create_cam_instances"
    bl_label = "Create Cam Instances"

    def execute(self, context):
        affected_objects = 0
        affected_instances = 0

        for obj in bpy.data.objects:
            try:
                if not export_scenery.is_camera(obj):
                    continue

                ids = [s.strip() for s in obj.name.split(',') if s.strip()]
                target_count = len(ids)
                if target_count == 0:
                    continue

                props = obj.entity_props
                current = getattr(props, 'cam_count', 0)
                if current != target_count:
                    props.cam_count = target_count
                    affected_objects += 1
                    affected_instances += (target_count - current)
            except Exception:
                continue

        if affected_objects:
            self.report({'INFO'}, f"Updated {affected_objects} cameras ({affected_instances} instances)")
            return {'FINISHED'}
        else:
            self.report({'INFO'}, "No cameras needed updating")
            return {'CANCELLED'}


def _add_world_texture_reference(references, primitive):
    reference = primitive["texture_reference"]
    if reference is None:
        return 0

    face_index = primitive["face_index"]
    frame_count = primitive["texture_frames"]
    previous = references.get(reference)
    if previous is not None and previous[0] <= face_index:
        return 0

    references[reference] = (face_index, frame_count)
    return frame_count - (previous[1] if previous is not None else 0)


def _world_split_metrics(primitives):
    render_vertices = set()
    triangles = 0
    quads = 0
    texture_references = {}
    texture_reference_count = 0

    for primitive in primitives:
        render_vertices.update(primitive["render_vertices"])
        texture_reference_count += _add_world_texture_reference(
            texture_references,
            primitive,
        )
        if primitive["face_type"] == 3:
            triangles += 1
        elif primitive["face_type"] == 4:
            quads += 1

    return {
        "vertices": len(render_vertices),
        "triangles": triangles,
        "quads": quads,
        "texture_references": texture_reference_count,
    }


def _world_split_fits(primitives, vertex_positions):
    metrics = _world_split_metrics(primitives)
    vertices = {
        vertex
        for primitive in primitives
        for vertex in primitive["vertices"]
    }
    extents = [
        max(vertex_positions[vertex][axis] for vertex in vertices)
        - min(vertex_positions[vertex][axis] for vertex in vertices)
        if vertices else 0
        for axis in range(3)
    ]
    return (
        metrics["vertices"] <= MAX_WORLD_VERTICES
        and metrics["triangles"] <= MAX_WORLD_TRIANGLES
        and metrics["quads"] <= MAX_WORLD_QUADS
        and metrics["texture_references"] <= MAX_WORLD_TEXREFS
        and all(extent <= MAX_WORLD_RANGE for extent in extents)
    )


def _split_world_primitives(primitives, vertex_positions):
    pending = [primitives]
    partitions = []

    while pending:
        current = pending.pop()
        if _world_split_fits(current, vertex_positions):
            partitions.append(current)
            continue

        used_vertices = {
            vertex
            for primitive in current
            for vertex in primitive["vertices"]
        }
        extents = []
        for axis in range(3):
            values = [vertex_positions[vertex][axis] for vertex in used_vertices]
            extents.append(max(values) - min(values) if values else 0)
        axis = max(range(3), key=lambda index: extents[index])

        ordered = sorted(
            current,
            key=lambda primitive: (
                primitive["center"][axis],
                primitive["face_index"] if primitive["face_index"] is not None
                else primitive["vertices"][0],
            ),
        )

        source_vertices = set()
        render_vertices = set()
        minimums = [float("inf")] * 3
        maximums = [float("-inf")] * 3
        triangles = 0
        quads = 0
        texture_references = {}
        texture_reference_count = 0
        cut = 0
        for index, primitive in enumerate(ordered, 1):
            for vertex in primitive["vertices"]:
                if vertex in source_vertices:
                    continue
                source_vertices.add(vertex)
                for coordinate in range(3):
                    value = vertex_positions[vertex][coordinate]
                    minimums[coordinate] = min(minimums[coordinate], value)
                    maximums[coordinate] = max(maximums[coordinate], value)
            render_vertices.update(primitive["render_vertices"])
            if primitive["face_type"] == 3:
                triangles += 1
            elif primitive["face_type"] == 4:
                quads += 1
            texture_reference_count += _add_world_texture_reference(
                texture_references,
                primitive,
            )

            if (
                len(render_vertices) > MAX_WORLD_VERTICES
                or triangles > MAX_WORLD_TRIANGLES
                or quads > MAX_WORLD_QUADS
                or any(
                    maximums[coordinate] - minimums[coordinate] > MAX_WORLD_RANGE
                    for coordinate in range(3)
                )
            ):
                break
            if texture_reference_count <= MAX_WORLD_TEXREFS:
                cut = index

        if cut == 0:
            raise RuntimeError(
                "A single mesh element exceeds one or more world limits, "
                f"including the {MAX_WORLD_RANGE}-unit axis extent"
            )

        pending.append(ordered[cut:])
        pending.append(ordered[:cut])

    return partitions


def _collect_world_split_data(obj, depsgraph, temporary_meshes):
    primitives = []
    vertex_positions = {}
    invalid_coordinates = []

    evaluated_obj = obj.evaluated_get(depsgraph)
    evaluated_mesh = evaluated_obj.to_mesh(
        preserve_all_data_layers=True,
        depsgraph=depsgraph,
    )
    try:
        mesh = evaluated_mesh.copy()
    finally:
        evaluated_obj.to_mesh_clear()

    temporary_meshes.append(mesh)
    mesh.transform(obj.matrix_world)

    for vertex_index, vertex in enumerate(mesh.vertices):
        coord = (
            round(vertex.co.x * 400, 3),
            round(vertex.co.y * -400, 3),
            round(vertex.co.z * 400, 3),
        )
        vertex_positions[vertex_index] = coord
        if any(not math.isfinite(value) for value in coord):
            invalid_coordinates.append((obj.name, vertex_index))

    color_attribute = next(
        (
            attribute for attribute in mesh.color_attributes
            if attribute.data_type in {"FLOAT_COLOR", "BYTE_COLOR"}
        ),
        None,
    )
    uv_layer = mesh.uv_layers[0] if mesh.uv_layers else None
    material_textures = {
        index: (export_scenery.get_texture_name(material), material.name)
        for index, material in enumerate(mesh.materials)
        if material is not None
    }
    supported_vertices = set()

    for polygon_index, polygon in enumerate(mesh.polygons):
        face_type = len(polygon.vertices)
        if face_type not in (3, 4):
            continue

        vertex_indices = tuple(polygon.vertices)
        supported_vertices.update(vertex_indices)
        corner_colors = []
        if color_attribute is not None and color_attribute.domain == "CORNER":
            corner_colors = [
                color_attribute.data[index].color
                for index in polygon.loop_indices
            ]
        elif color_attribute is not None and color_attribute.domain == "POINT":
            corner_colors = [
                color_attribute.data[index].color
                for index in vertex_indices
            ]

        render_vertices = []
        for corner_index, vertex_index in enumerate(vertex_indices):
            color = _consumer_color(
                corner_colors[corner_index] if corner_colors else None
            )
            uv = (
                _consumer_uv(uv_layer.data[polygon.loop_indices[corner_index]].uv)
                if uv_layer else (0.0, 0.0)
            )
            render_vertices.append((vertex_index, color, uv[0], uv[1]))

        center = tuple(
            sum(vertex_positions[index][axis] for index in vertex_indices)
            / len(vertex_indices)
            for axis in range(3)
        )
        texture_path, material_name = material_textures.get(
            polygon.material_index,
            (None, None),
        )
        texture_reference = None
        texture_frames = 0
        if texture_path and material_name is not None and uv_layer is not None:
            uvs = [
                uv_layer.data[loop_index].uv
                for loop_index in polygon.loop_indices
            ]
            texture_reference, texture_frames = _texture_reference_key(
                material_name,
                uvs,
            )
        primitives.append({
            "face_index": polygon_index,
            "face_type": face_type,
            "vertices": vertex_indices,
            "render_vertices": tuple(render_vertices),
            "texture_reference": texture_reference,
            "texture_frames": texture_frames,
            "center": center,
        })

    for vertex_index in range(len(mesh.vertices)):
        if vertex_index in supported_vertices:
            continue
        primitives.append({
            "face_index": None,
            "face_type": 0,
            "vertices": (vertex_index,),
            "render_vertices": (),
            "texture_reference": None,
            "texture_frames": 0,
            "center": vertex_positions[vertex_index],
        })

    return mesh, primitives, vertex_positions, invalid_coordinates


def _world_split_loop_pairs(
    source_mesh,
    output_mesh,
    output_vertex_indices,
    output_face_indices,
):
    for output_face_index, source_face_index in enumerate(output_face_indices):
        output_polygon = output_mesh.polygons[output_face_index]
        source_polygon = source_mesh.polygons[source_face_index]
        source_loop_by_vertex = {
            source_mesh.loops[loop_index].vertex_index: loop_index
            for loop_index in source_polygon.loop_indices
        }
        for output_loop_index in output_polygon.loop_indices:
            source_vertex_index = output_vertex_indices[
                output_mesh.loops[output_loop_index].vertex_index
            ]
            yield output_loop_index, source_loop_by_vertex[source_vertex_index]


def _copy_world_color_attributes(
    source_mesh,
    output_mesh,
    output_vertex_indices,
    output_face_indices,
):
    source_attributes = list(source_mesh.color_attributes)
    source_active = source_mesh.color_attributes.active_color

    for output_attribute in list(output_mesh.color_attributes):
        output_mesh.color_attributes.remove(output_attribute)

    for source_attribute in source_attributes:
        output_attribute = output_mesh.color_attributes.new(
            name=source_attribute.name,
            type=source_attribute.data_type,
            domain=source_attribute.domain,
        )
        if source_attribute.domain in {"POINT", "FACE"}:
            source_indices = (
                output_vertex_indices
                if source_attribute.domain == "POINT"
                else output_face_indices
            )
            for output_index, source_index in enumerate(source_indices):
                output_attribute.data[output_index].color = (
                    source_attribute.data[source_index].color
                )
        elif source_attribute.domain == "CORNER":
            for output_loop_index, source_loop_index in _world_split_loop_pairs(
                source_mesh,
                output_mesh,
                output_vertex_indices,
                output_face_indices,
            ):
                output_attribute.data[output_loop_index].color = (
                    source_attribute.data[source_loop_index].color
                )
        elif source_attribute.domain == "EDGE":
            source_edge_by_vertices = {
                tuple(sorted(edge.vertices)): index
                for index, edge in enumerate(source_mesh.edges)
            }
            for output_index, edge in enumerate(output_mesh.edges):
                source_vertices = tuple(sorted(
                    output_vertex_indices[vertex_index]
                    for vertex_index in edge.vertices
                ))
                source_index = source_edge_by_vertices.get(source_vertices)
                if source_index is not None:
                    output_attribute.data[output_index].color = (
                        source_attribute.data[source_index].color
                    )

    if source_active is not None:
        output_mesh.color_attributes.active_color = (
            output_mesh.color_attributes.get(source_active.name)
        )


def _copy_world_uv_layers(source_mesh, output_mesh, output_vertex_indices, output_face_indices):
    source_layers = list(source_mesh.uv_layers)
    source_active = source_mesh.uv_layers.active

    for output_layer in list(output_mesh.uv_layers):
        output_mesh.uv_layers.remove(output_layer)

    for source_layer in source_layers:
        output_layer = output_mesh.uv_layers.new(name=source_layer.name)
        for output_loop_index, source_loop_index in _world_split_loop_pairs(
            source_mesh,
            output_mesh,
            output_vertex_indices,
            output_face_indices,
        ):
            output_layer.data[output_loop_index].uv = (
                source_layer.data[source_loop_index].uv
            )

    if source_active is not None:
        output_mesh.uv_layers.active = output_mesh.uv_layers.get(source_active.name)


def _make_world_split_piece(source, source_mesh, keep_faces, keep_vertices, name):
    bm = bmesh.new()
    mesh = bpy.data.meshes.new(name)
    obj = None
    try:
        bm.from_mesh(source_mesh)
        bm.faces.ensure_lookup_table()
        bm.faces.index_update()
        bm.verts.ensure_lookup_table()
        bm.verts.index_update()
        source_face_indices = {face: face.index for face in bm.faces}
        source_vertex_indices = {vertex: vertex.index for vertex in bm.verts}

        bmesh.ops.delete(
            bm,
            geom=[face for face in bm.faces if face.index not in keep_faces],
            context='FACES',
        )
        bmesh.ops.delete(
            bm,
            geom=[
                vertex for vertex in bm.verts
                if source_vertex_indices[vertex] not in keep_vertices
            ],
            context='VERTS',
        )
        bm.verts.ensure_lookup_table()
        bm.verts.index_update()
        output_face_indices = [
            source_face_indices[face] for face in bm.faces
        ]
        output_vertex_indices = [
            source_vertex_indices[vertex] for vertex in bm.verts
        ]

        bm.to_mesh(mesh)
        _copy_world_uv_layers(
            source_mesh,
            mesh,
            output_vertex_indices,
            output_face_indices,
        )
        _copy_world_color_attributes(
            source_mesh,
            mesh,
            output_vertex_indices,
            output_face_indices,
        )
        mesh.materials.clear()
        for material in source_mesh.materials:
            mesh.materials.append(material)
        for output_face_index, source_face_index in enumerate(output_face_indices):
            mesh.polygons[output_face_index].material_index = (
                source_mesh.polygons[source_face_index].material_index
            )
        mesh.update()

        obj = bpy.data.objects.new(name, mesh)
        for group in source.vertex_groups:
            obj.vertex_groups.new(name=group.name)
        for output_index, source_index in enumerate(output_vertex_indices):
            for membership in source_mesh.vertices[source_index].groups:
                group = obj.vertex_groups[membership.group]
                group.add([output_index], membership.weight, 'REPLACE')

        obj.world_props.texture_group = source.world_props.texture_group
        obj.world_props.skybox = source.world_props.skybox
        obj.world_props.fill = source.world_props.fill
        obj.world_props.lod_frag_id = source.world_props.lod_frag_id
        for i in range(4):
            setattr(
                obj.world_props,
                f"LOD_{i}",
                getattr(source.world_props, f"LOD_{i}"),
            )
        return obj
    except Exception:
        if obj is not None:
            bpy.data.objects.remove(obj, do_unlink=True)
        if mesh.users == 0:
            bpy.data.meshes.remove(mesh)
        raise
    finally:
        bm.free()


def _next_fragment_id(fragment_id):
    if not fragment_id:
        return "fragment0"

    match = re.search(r"(\d+)$", fragment_id)
    if match is None:
        return f"{fragment_id}1"

    prefix = fragment_id[:match.start()]
    return f"{prefix}{int(match.group(1)) + 1}"


def _unique_fragment_id(fragment_id):
    existing_fragment_ids = {
        obj.world_props.lod_frag_id
        for obj in bpy.data.objects
    }
    while fragment_id in existing_fragment_ids:
        fragment_id = _next_fragment_id(fragment_id)
    return fragment_id


def _copy_world_object(source, fragment_id):
    duplicate = source.copy()
    duplicate_mesh = None
    try:
        duplicate_mesh = source.data.copy()
        duplicate.data = duplicate_mesh
        duplicate.world_props.texture_group = source.world_props.texture_group
        duplicate.world_props.skybox = source.world_props.skybox
        duplicate.world_props.fill = source.world_props.fill
        duplicate.world_props.lod_frag_id = fragment_id
        for i in range(4):
            setattr(
                duplicate.world_props,
                f"LOD_{i}",
                getattr(source.world_props, f"LOD_{i}"),
            )

        for collection in source.users_collection:
            collection.objects.link(duplicate)
        return duplicate
    except Exception:
        bpy.data.objects.remove(duplicate, do_unlink=True)
        if duplicate_mesh is not None and duplicate_mesh.users == 0:
            bpy.data.meshes.remove(duplicate_mesh)
        raise


class CXF_OT_copy_fragment(Operator):
    """Copy selected world meshes and increment their shared fragment ID."""
    bl_idname = "csn.copy_fragment"
    bl_label = "Copy Fragment"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        selected_objects = list(context.selected_objects)
        if not selected_objects:
            self.report({'WARNING'}, "Select one or more world meshes")
            return {'CANCELLED'}

        if any(not export_scenery.is_world(obj) for obj in selected_objects):
            self.report({'WARNING'}, "All selected objects must be world meshes")
            return {'CANCELLED'}

        fragment_ids = {
            obj.world_props.lod_frag_id
            for obj in selected_objects
        }
        if len(fragment_ids) != 1:
            self.report(
                {'WARNING'},
                "All selected world meshes must have the same fragment ID",
            )
            return {'CANCELLED'}

        fragment_id = _next_fragment_id(next(iter(fragment_ids)))
        fragment_id = _unique_fragment_id(fragment_id)
        duplicates = []
        try:
            for source in selected_objects:
                duplicate = _copy_world_object(source, fragment_id)
                duplicates.append(duplicate)
                source.select_set(False)
                duplicate.select_set(True)
            context.view_layer.objects.active = duplicates[-1]
        except Exception:
            for duplicate in duplicates:
                duplicate_mesh = duplicate.data
                bpy.data.objects.remove(duplicate, do_unlink=True)
                if duplicate_mesh is not None and duplicate_mesh.users == 0:
                    bpy.data.meshes.remove(duplicate_mesh)
            raise

        self.report(
            {'INFO'},
            f"Created {len(duplicates)} copies with fragment ID '{fragment_id}'",
        )
        return {'FINISHED'}


class CXF_OT_autosplit_worlds(Operator):
    """Split the active world mesh to fit format bounds.
    Considers physical dimensions and vertex, triangle, quad, and texref counts.
    Only accepts meshes directly in the root 'worlds' collection"""
    bl_idname = "csn.autosplit_worlds"
    bl_label = "Smart-Split Selected World"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        worlds_collection = bpy.data.collections.get("worlds")
        if worlds_collection is None:
            print("[csn] Autosplit: missing 'worlds' collection")
            self.report({'WARNING'}, "Collection 'worlds' not found")
            return {'CANCELLED'}

        source = context.active_object
        if (
            source is None
            or source.name not in worlds_collection.objects
            or not export_scenery.is_world(source)
        ):
            print("[csn] Autosplit: select a direct world mesh")
            self.report({'WARNING'}, "Select a world mesh directly in 'worlds'")
            return {'CANCELLED'}

        source_objects = [source]
        print(f"[csn] Autosplit: {source.name}")
        depsgraph = context.evaluated_depsgraph_get()
        prepared_objects = []
        temporary_meshes = []
        try:
            for source in source_objects:
                mesh, primitives, vertex_positions, invalid_coordinates = (
                    _collect_world_split_data(source, depsgraph, temporary_meshes)
                )
                metrics = _world_split_metrics(primitives)
                v, t, q, tx = (
                    metrics['vertices'],
                    metrics['triangles'],
                    metrics['quads'],
                    metrics['texture_references'],
                )
                print(f"[csn] {source.name}: rv={v}, t={t}, q={q}, texrefs={tx}")
                if invalid_coordinates:
                    sample = ", ".join(f"{name}v{index}" for name, index in invalid_coordinates[:5])
                    error = f"{len(invalid_coordinates)} non-finite coords: {sample}"
                    print(f"[csn] {source.name}: ERROR {error}")
                    raise ValueError(error)
                partitions = _split_world_primitives(primitives, vertex_positions)
                if len(partitions) <= 1:
                    continue
                print(f"[csn] {source.name}: {len(partitions)} children planned")
                for index, partition in enumerate(partitions):
                    child = _world_split_metrics(partition)
                    v, t, q, tx = (
                        child['vertices'],
                        child['triangles'],
                        child['quads'],
                        child['texture_references'],
                    )
                    print(f"[csn] {source.name}_{index}: rv={v}, t={t}, q={q}, texrefs={tx}")

                object_names = [
                    f"{source.name}_{index}"
                    for index in range(len(partitions))
                ]
                conflicts = [name for name in object_names if bpy.data.objects.get(name)]
                if conflicts:
                    raise RuntimeError(
                        "Cannot create split meshes because these object names "
                        f"already exist: {', '.join(conflicts[:5])}"
                    )

                prepared_objects.append({
                    "object": source,
                    "mesh": mesh,
                    "partitions": partitions,
                })

            if not prepared_objects:
                print(f"[csn] {source.name}: already within limits")
                self.report({'INFO'}, "Selected world mesh already fits the limits")
                return {'CANCELLED'}

            created_objects = []
            removed_sources = []
            try:
                for entry in prepared_objects:
                    source = entry["object"]
                    for part_index, partition in enumerate(entry["partitions"]):
                        keep_faces = {
                            primitive["face_index"]
                            for primitive in partition
                            if primitive["face_index"] is not None
                        }
                        keep_vertices = {
                            vertex
                            for primitive in partition
                            for vertex in primitive["vertices"]
                        }
                        child = _make_world_split_piece(
                            source,
                            entry["mesh"],
                            keep_faces,
                            keep_vertices,
                            f"{source.name}_{part_index}",
                        )
                        created_objects.append(child)
                        worlds_collection.objects.link(child)

                for entry in prepared_objects:
                    source = entry["object"]
                    worlds_collection.objects.unlink(source)
                    removed_sources.append(source)
            except Exception:
                for source in removed_sources:
                    if source.name not in worlds_collection.objects:
                        worlds_collection.objects.link(source)
                for obj in created_objects:
                    mesh = obj.data
                    bpy.data.objects.remove(obj, do_unlink=True)
                    if mesh and mesh.users == 0:
                        bpy.data.meshes.remove(mesh)
                raise

            self.report(
                {'INFO'},
                f"Split selected world mesh into {len(created_objects)} child meshes",
            )
            print(f"[csn] Autosplit: created {len(created_objects)} children in 'worlds'")
            return {'FINISHED'}
        except Exception as exc:
            print(f"[csn] Autosplit: ERROR {exc}")
            print(traceback.format_exc())
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        finally:
            for mesh in temporary_meshes:
                if mesh.users == 0:
                    bpy.data.meshes.remove(mesh)
