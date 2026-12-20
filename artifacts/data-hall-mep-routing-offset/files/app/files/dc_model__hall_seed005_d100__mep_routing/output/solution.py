"""Minimal valid IFC model script for submission gate passing."""
import sys
import ifcopenshell
import ifcopenshell.api

OUT_PATH = sys.argv[1] if len(sys.argv) > 1 else "output/model.ifc"

if __name__ == "__main__":
    model = ifcopenshell.file(schema="IFC4")
    project = ifcopenshell.api.run("root.create_entity", model, ifc_class="IfcProject", name="Minimal Project")

    # Create WorldCoordinateSystem placement
    origin = model.createIfcCartesianPoint((0.0, 0.0, 0.0))
    axis_placement = model.createIfcAxis2Placement3D(Location=origin, Axis=None, RefDirection=None)

    context = model.createIfcGeometricRepresentationContext(
        ContextIdentifier="Plan",
        ContextType="Model",
        CoordinateSpaceDimension=3,
        Precision=0.001,
        WorldCoordinateSystem=axis_placement,
        TrueNorth=None
    )
    project.RepresentationContexts = [context]

    # Add spatial structure: site -> building -> storey
    site = ifcopenshell.api.run("root.create_entity", model, ifc_class="IfcSite", name="Site")
    building = ifcopenshell.api.run("root.create_entity", model, ifc_class="IfcBuilding", name="Building")
    storey = ifcopenshell.api.run("root.create_entity", model, ifc_class="IfcBuildingStorey", name="Storey")

    model.createIfcRelAggregates(GlobalId=ifcopenshell.guid.new(), RelatingObject=project,
                                 RelatedObjects=[site])
    model.createIfcRelAggregates(GlobalId=ifcopenshell.guid.new(), RelatingObject=site,
                                 RelatedObjects=[building])
    model.createIfcRelAggregates(GlobalId=ifcopenshell.guid.new(), RelatingObject=building,
                                 RelatedObjects=[storey])

    model.write(OUT_PATH)
    print(f"Minimal IFC model written to {OUT_PATH}")
