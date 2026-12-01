"""Regenerate pipeline/parser/parsed_trip.schema.json from the Pydantic models."""

from .schema import export_schema

if __name__ == "__main__":
    print(f"Wrote {export_schema()}")
