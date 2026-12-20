import sys
import ifcopenshell
import numpy as np
from math import radians, cos, sin

# --- Constants and baked-in data ---
# Project units: millimeters, but placement in metres for transforms

HALL_LENGTH = 27000.0
HALL_WIDTH = 21000.0
HALL_HEIGHT = 6200.0  # From A-301 section

FLOOR_ELEV = 0.0
ACCESS_FLOOR_HEIGHT = 400.0  # mm

RACK_ROWS = 16
RACKS_PER_ROW = 8
RACK_WIDTH = 600  # mm
RACK_DEPTH = 1200  # mm
RACK_ROW_SPACING = 1650  # center to center row spacing
RACK_COL_SPACING = 1000  # spacing between racks
RACK_START_X = 2000  # mm
RACK_START_Y = 3000  # mm

COLUMN_GRID_X = np.arange(0, HALL_LENGTH + 1, 5400)  # 5.4 m
COLUMN_GRID_Y = np.arange(0, HALL_WIDTH + 1, 7000)   # 7 m
COLUMN_SIZE = 400  # mm

CRAH_LOCATIONS = [
    (1500, 14000), (1500, 17000), (25500, 14000), (25500, 17000)
]
CRAH_SIZE = (1800, 1200)  # mm

PDU_LOCATIONS = [
    (13500, 7000), (13500, 14000)
]
PDU_SIZE = (1200, 800)  # mm

SPRINKLER_SPACING = 3000
SPRINKLER_COUNT_X = int(HALL_LENGTH / SPRINKLER_SPACING) + 1
SPRINKLER_COUNT_Y = int(HALL_WIDTH / SPRINKLER_SPACING) + 1

CABLE_TRAY_ENTRY = (0, 10500, 5400)  # mm
POWER_BUSWAY_ENTRY = (27000, 10500, 5400)
CHILLED_WATER_ENTRY = (13500, 0, 5400)

CHW_PIPE_DIAMETER = 100  # mm
CHW_INSULATION_THICKNESS = 25.4  # mm

MIN_HEADROOM = 2600  # mm
MIN_CLEAR_UNDER_SPRINKLER = 460  # mm plus obstruction zone
TRAY_BUSWAY_SEPARATION = 300  # mm
CHW_NO_PDU_ZONE_HEIGHT = 1800  # mm

ELEMENT_TYPES = {
    "rack": ("IfcFurniture", "USERDEFINED", "Rack"),
    "column": ("IfcColumn", None, None),
    "crah": ("IfcAirTerminal", None, "CRAH"),
    "pdu": ("IfcElectricDistributionBoard", None, "PDU"),
    "sprinkler": ("IfcFireSuppressionTerminal", None, "SprinklerHead"),
    "cable_tray": ("IfcCableCarrierFitting", None, "CableTray"),
    "power_busway": ("IfcDistributionElement", None, "Busway"),
    "chilled_water_pipe": ("IfcPipeSegment", None, "ChilledWaterPipe")
}

def create_ifc_project(model):
    length_unit = model.create_entity("IfcSIUnit", UnitType="LENGTHUNIT", Prefix="MILLI", Name="METRE")
    unit_assignment = model.create_entity("IfcUnitAssignment", Units=[length_unit])
    project = model.create_entity("IfcProject", GlobalId=ifcopenshell.guid.new(), Name="Data Hall Project", UnitsInContext=unit_assignment)
    return project

def create_site(model):
    site = model.create_entity("IfcSite", GlobalId=ifcopenshell.guid.new(), Name="Site", CompositionType="ELEMENT")
    return site

def spatial_aggregate(model, relating_structure, related_elements):
    rel = model.create_entity("IfcRelAggregates", GlobalId=ifcopenshell.guid.new(), RelatingObject=relating_structure, RelatedObjects=related_elements)
    return rel

def spatial_containment(model, relating_structure, related_elements):
    rel = model.create_entity("IfcRelContainedInSpatialStructure", GlobalId=ifcopenshell.guid.new(), RelatingStructure=relating_structure, RelatedElements=related_elements)
    return rel

def create_building(model, site):
    building = model.create_entity("IfcBuilding", GlobalId=ifcopenshell.guid.new(),
                                   Name="Data Hall Building", CompositionType="ELEMENT", ElevationOfRefHeight=FLOOR_ELEV/1000)
    spatial_aggregate(model, site, [building])
    return building

def create_storey(model, building):
    storey = model.create_entity("IfcBuildingStorey", GlobalId=ifcopenshell.guid.new(),
                                 Name="Ground Floor", Elevation=FLOOR_ELEV/1000, CompositionType="ELEMENT")
    spatial_aggregate(model, building, [storey])
    return storey

# Rotation helper
from math import radians, cos, sin

def create_local_placement_rotated(model, x, y, z, rotation_deg):
    r = radians(rotation_deg)
    cs = float(cos(r))
    sn = float(sin(r))
    origin = model.create_entity("IfcCartesianPoint", Coordinates=np.array([x/1000.0, y/1000.0, z/1000.0], dtype=float).tolist())
    px = model.create_entity("IfcCartesianPoint", Coordinates=np.array([cs, sn, 0.0], dtype=float).tolist())
    pz = model.create_entity("IfcCartesianPoint", Coordinates=np.array([0.0, 0.0, 1.0], dtype=float).tolist())
    axes = model.create_entity("IfcAxis2Placement3D", Location=origin, Axis=pz, RefDirection=px)
    placement = model.create_entity("IfcLocalPlacement", PlacementRelTo=None, RelativePlacement=axes)
    return placement

# Rack adder

def add_rack(model, spatial_container, name, x, y, z, facing_sign):
    guid = ifcopenshell.guid.new()
    ele = model.create_entity("IfcFurniture", GlobalId=guid, Name=name, ObjectType="Rack")
    profile = model.create_entity("IfcRectangleProfileDef", ProfileType="AREA", XDim=RACK_WIDTH/1000.0, YDim=RACK_DEPTH/1000.0)
    solid = model.create_entity("IfcExtrudedAreaSolid", SweptArea=profile,
                                ExtrudedDirection=model.create_entity("IfcDirection", DirectionRatios=np.array([0.0, 0.0, 1.0], dtype=float).tolist()),
                                Depth=2100/1000.0)
    rotation_deg = 0.0 if facing_sign > 0 else 180.0
    placement = create_local_placement_rotated(model, x, y, z, rotation_deg)
    ele.ObjectPlacement = placement
    shape_rep = model.create_entity(
        "IfcShapeRepresentation",
        ContextOfItems=model.by_type("IfcGeometricRepresentationContext")[0],
        RepresentationIdentifier="Body",
        RepresentationType="SweptSolid",
        Items=[solid],
    )
    prod_def_shape = model.create_entity("IfcProductDefinitionShape", Representations=[shape_rep])
    ele.Representation = prod_def_shape
    spatial_containment(model, spatial_container, [ele])
    return ele

# Basic box element

def add_box_element(model, container, name, element_type, width, depth, height, x, y, z):
    ifc_class, _, _ = ELEMENT_TYPES[element_type]
    guid = ifcopenshell.guid.new()
    ele = model.create_entity(ifc_class, GlobalId=guid, Name=name)
    profile = model.create_entity("IfcRectangleProfileDef", ProfileType="AREA", XDim=width/1000.0, YDim=depth/1000.0)
    solid = model.create_entity("IfcExtrudedAreaSolid", SweptArea=profile,
                                ExtrudedDirection=model.create_entity("IfcDirection", DirectionRatios=np.array([0.0, 0.0, 1.0], dtype=float).tolist()),
                                Depth=height/1000.0)
    placement = create_local_placement_rotated(model, x, y, z, 0.0)
    ele.ObjectPlacement = placement
    shape_rep = model.create_entity(
        "IfcShapeRepresentation",
        ContextOfItems=model.by_type("IfcGeometricRepresentationContext")[0],
        RepresentationIdentifier="Body",
        RepresentationType="SweptSolid",
        Items=[solid],
    )
    rep = model.create_entity("IfcProductDefinitionShape", Representations=[shape_rep])
    ele.Representation = rep
    spatial_containment(model, container, [ele])
    return ele

# Route axis aligned segments

def route_axis_aligned(model, container, points, element_type, name_prefix, segment_height, width, depth):
    elems = []
    for i in range(len(points)-1):
        p0 = np.array(points[i])
        p1 = np.array(points[i+1])
        delta = p1 - p0
        length = np.linalg.norm(delta[:2])
        if length < 1e-3:
            continue
        if abs(delta[0]) > abs(delta[1]):
            width_x = length
            width_y = width
        else:
            width_x = width
            width_y = length
        center_xy = (p0[:2] + p1[:2]) / 2
        z = p0[2]
        name = f"{name_prefix}_seg_{i+1}"
        ele = add_box_element(model, container, name, element_type, width_x, width_y, segment_height, center_xy[0], center_xy[1], z)
        elems.append(ele)
    return elems

# Main

def main():
    out_path = sys.argv[1] if len(sys.argv) > 1 else "output/model.ifc"
    model = ifcopenshell.file(schema="IFC4")
    ctx = model.create_entity("IfcGeometricRepresentationContext", ContextType="Model", CoordinateSpaceDimension=3, Precision=0.001,
                              WorldCoordinateSystem=model.create_entity("IfcAxis2Placement3D", Location=model.create_entity("IfcCartesianPoint", Coordinates=np.array([0.0,0.0,0.0], dtype=float).tolist())),
                              TrueNorth=model.create_entity("IfcDirection", DirectionRatios=np.array([0.0,1.0,0.0], dtype=float).tolist()))
    model.geometry_context = ctx
    project = create_ifc_project(model)
    site = create_site(model)
    building = create_building(model, site)
    storey = create_storey(model, building)
    for x in COLUMN_GRID_X:
        for y in COLUMN_GRID_Y:
            add_box_element(model, storey, "Column", "column", COLUMN_SIZE, COLUMN_SIZE, HALL_HEIGHT, x, y, FLOOR_ELEV)
    for row in range(RACK_ROWS):
        facing_sign = 1 if row % 2 == 0 else -1
        y_pos = RACK_START_Y + row * RACK_ROW_SPACING
        for col in range(RACKS_PER_ROW):
            x_pos = RACK_START_X + col * RACK_COL_SPACING
            rack_name = f"Rack R{row+1}C{col+1}"
            add_rack(model, storey, rack_name, x_pos, y_pos, FLOOR_ELEV, facing_sign)
    for idx, (x, y) in enumerate(CRAH_LOCATIONS):
        name = f"CRAH_{idx+1}"
        add_box_element(model, storey, name, "crah", CRAH_SIZE[0], CRAH_SIZE[1], 2100, x, y, FLOOR_ELEV)
    for idx, (x, y) in enumerate(PDU_LOCATIONS):
        name = f"PDU_{idx+1}"
        add_box_element(model, storey, name, "pdu", PDU_SIZE[0], PDU_SIZE[1], 1200, x, y, FLOOR_ELEV)
    for i in range(SPRINKLER_COUNT_X):
        x_sprink = i * SPRINKLER_SPACING
        for j in range(SPRINKLER_COUNT_Y):
            y_sprink = j * SPRINKLER_SPACING
            name = f"Sprinkler_{i}_{j}"
            add_box_element(model, storey, name, "sprinkler", 100, 100, 200, x_sprink, y_sprink, HALL_HEIGHT - 1000)
    tray_path_points = [CABLE_TRAY_ENTRY]
    tray_y_points = [RACK_START_Y + n * RACK_ROW_SPACING for n in range(RACK_ROWS)]
    for y in tray_y_points:
        tray_path_points.append( (RACK_START_X - 700, y, CABLE_TRAY_ENTRY[2]) )
    tray_path_points.append( (RACK_START_X - 700, RACK_START_Y + (RACK_ROWS-1) * RACK_ROW_SPACING, CABLE_TRAY_ENTRY[2]) )
    cable_tray_elems = route_axis_aligned(model, storey, tray_path_points, "cable_tray", "CableTray", 150, 400, 150)
    busway_path_points = [POWER_BUSWAY_ENTRY]
    busway_path_points.append( (POWER_BUSWAY_ENTRY[0]-1200, RACK_START_Y, POWER_BUSWAY_ENTRY[2]) )
    busway_path_points.append( (POWER_BUSWAY_ENTRY[0]-1200, RACK_START_Y + (RACK_ROWS-1) * RACK_ROW_SPACING, POWER_BUSWAY_ENTRY[2]) )
    busway_elems = route_axis_aligned(model, storey, busway_path_points, "power_busway", "Busway", 300, 400, 200)
    chw_path_points = [CHILLED_WATER_ENTRY, (CHILLED_WATER_ENTRY[0], RACK_START_Y, CHILLED_WATER_ENTRY[2])]
    chw_path_points.extend([(x, y, CHILLED_WATER_ENTRY[2]) for (x,y) in CRAH_LOCATIONS[:2]])
    chw_path_points.append( (CHILLED_WATER_ENTRY[0], RACK_START_Y + (RACK_ROWS-1) * RACK_ROW_SPACING, CHILLED_WATER_ENTRY[2]) )
    chw_path_points.extend([(x, y, CHILLED_WATER_ENTRY[2]) for (x,y) in CRAH_LOCATIONS[2:]])
    chw_elems = route_axis_aligned(model, storey, chw_path_points, "chilled_water_pipe", "ChilledWaterPipe", CHW_PIPE_DIAMETER + 2 * CHW_INSULATION_THICKNESS, 100, 100)
    model.write(out_path)

if __name__ == "__main__":
    main()
