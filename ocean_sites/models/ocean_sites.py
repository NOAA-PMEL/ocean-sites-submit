import enum
import re
from datetime import datetime
from typing import Optional

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationInfo,
    field_validator,
    model_validator,
)
from sqlalchemy import Enum
from portal_core.models import OadsMetadataSchema


# ---- Global Attribute Enums & Schema -------

class DataMode(str, enum.Enum):
    REAL_TIME = "R"
    PROVISIONAL = "P"
    DELAYED = "D"
    MIXED = "M"

    @property
    def label(self):
        labels = {
            "R": "Real-time data",
            "P": "Provisional data",
            "D": "Delayed mode data",
            "M": "Mixed",
        }
        return labels[self.value]


data_mode_db_enum = Enum(
    DataMode,
    native_enum=True,
    name="data_mode_enum",
    values_callable=lambda x: [item.value for item in x],
)


class DataType(str, enum.Enum):
    PROFILE = "OceanSITES profile data"
    TIME_SERIES = "OceanSITES time-series data"
    TRAJECTORY = "OceanSITES trajectory data"

    @property
    def label(self):
        return self.value


data_type_db_enum = Enum(
    DataType,
    native_enum=True,
    name="data_type_enum",
    values_callable=lambda x: [item.value for item in x],
)


class FormatVersion(str, enum.Enum):
    V1_1 = "1.1"
    V1_2 = "1.2"
    V1_3 = "1.3"
    V1_4 = "1.4"
    V1_5 = "1.5"

    @property
    def label(self):
        return self.value


format_version_db_enum = Enum(
    FormatVersion,
    native_enum=True,
    name="format_version_enum",
    values_callable=lambda x: [item.value for item in x],
)


class NetcdfGlobalAttributesSchema(BaseModel):
    """Strict schema for validation before final submission."""
    model_config = ConfigDict(from_attributes=True)

    site_code: str
    platform_code: str
    data_mode: DataMode
    data_type: DataType
    format_version: FormatVersion
    update_interval: str
    date_created: str
    geospatial_lat_min: float = Field(..., ge=-90, le=90)
    geospatial_lat_max: float = Field(..., ge=-90, le=90)
    geospatial_lon_min: float = Field(..., ge=-180, le=180)
    geospatial_lon_max: float = Field(..., ge=-180, le=180)
    geospatial_vertical_min: float
    geospatial_vertical_max: float
    time_coverage_start: datetime
    time_coverage_end: datetime
    extra_global_attrs: Optional[dict] = None

    @field_validator("time_coverage_start", "time_coverage_end", "date_created", mode="before")
    @classmethod
    def validate_iso8061_utc(cls, v: str) -> str:
        """
        Validates ISO 8601 combined date and time in UTC, requiring a trailing 'Z'.

        Accepted formats:
          - YYYY-MM-DDTHH:MM:SSZ
          - YYYY-MM-DDTHH:MM:SS.fffffZ
        """
        ISO8601_UTC_PATTERN = re.compile(
            r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z$"
        )
        if not isinstance(v, str):
            raise ValueError("datetime must be provided as a string in ISO 8601 UTC format")
        if not ISO8601_UTC_PATTERN.match(v):
            raise ValueError(
                f"'{v}' is not a valid ISO 8601 UTC datetime. "
                "Expected format: YYYY-MM-DDTHH:MM:SSZ orYYYY-MM-DDTHH:MM:SS.fffffZ"
            )
        return v

    @field_validator("update_interval", mode="before")
    @classmethod
    def validate_update_interval(cls, v: str) -> str:
        """
        Validates that update_interval is either:
          - "void" for data not updated on a schedule
          - A valid ISO 8601 duration in the form PnYnMnDTnHnM
        """
        if not isinstance(v, str):
            raise ValueError("update_interval must be a string")
        if v == "void":
            return v
        ISO8601_DURATION_PATTERN = re.compile(
            r"^P"
            r"(?!T?$)"
            r"(\d+Y)?(\d+M)?(\d+D)?"
            r"(T(?!$)(\d+H)?(\d+M)?)?"
            r"$"
        )
        if not ISO8601_DURATION_PATTERN.match(v):
            raise ValueError(
                f"'{v}' is not a valid update_interval. "
                "Use ISO 8601 duration format (e.g. PP1Y, P6M, PT12H, P1DT6H) "
                "or 'void' for data not updated on a schedule."
            )
        return v

    @model_validator(mode="after")
    def check_spatial_bounds(self, info: ValidationInfo):
        if self.geospatial_lat_min > self.geospatial_lat_max:
            raise ValueError(
                "geospatial_lat_max must be greater than or equal to geospatial_lat_min"
            )
        if self.geospatial_lon_min > self.geospatial_lon_max:
            raise ValueError(
                "geospatial_lon_max must be greater than or equal to geospatial_lon_min"
            )
        return self

    @model_validator(mode="after")
    def check_temporal_bounds(self):
        if self.time_coverage_start > self.time_coverage_end:
            raise ValueError(
                "time_coverage_start must be earlier than or equal to time_coverage_end"
            )
        return self


# ---- Dimension Schema -------

class NetcdfDimensionSchema(BaseModel):
    """Strict schema for validation - dimensions are fully known once the file is parsed."""
    model_config = ConfigDict(from_attributes=True)

    id: Optional[int]
    name: str
    size: int = Field(..., ge=0)
    unlimited: bool = False

    @model_validator(mode="after")
    def validate_zero_size_dimension(self):
        if self.size == 0 and not self.unlimited:
            raise ValueError("A zero-size dimension must be unlimited")
        return self


# ---- Variable Role Enum & Schemas -------

class VarType(str, enum.Enum):
    DATA = "data"
    COORDINATE = "coordinate"
    QC = "qc"
    DM = "dm"
    UNCERTAINTY = "uncertainty"
    INSTRUMENT = "instrument"

    @property
    def label(self):
        labels = {
            "data": "Data Variable",
            "coordinate": "Coordinate Variable",
            "qc": "QC Variable",
            "dm": "DM Variable",
            "uncertainty": "Uncertainty Variable",
            "instrument": "Instrument",
        }
        return labels[self.value]


var_type_db_enum = Enum(
    VarType,
    native_enum=True,
    name="var_type_enum",
    values_callable=lambda x: [item.value for item in x],
)


class NetcdfVariableBaseSchema(BaseModel):
    """Fields common to all variable types."""
    name: str
    var_type: VarType
    dtype: str
    dimensions: str
    extra_attrs: Optional[dict] = None
    observed_values: Optional[list | dict] = None


class NetcdfCoordinateVariableSchema(NetcdfVariableBaseSchema):
    """Strict schema for coordinate variables."""
    var_type: VarType = VarType.COORDINATE
    standard_name: str
    units: str
    axis: str


class NetcdfDataVariableSchema(NetcdfVariableBaseSchema):
    """Strict schema for data variables."""
    var_type: VarType = VarType.DATA
    standard_name: Optional[str] = None
    long_name: Optional[str] = None
    units: str
    fill_value: str = Field(alias="_FillValue")
    coordinates: Optional[str] = None


class NetcdfQCVariableSchema(NetcdfVariableBaseSchema):
    """Strict schema for QC variables."""
    var_type: VarType = VarType.QC
    units: Optional[str] = None
    fill_value: Optional[str] = Field(default=None, alias="_FillValue")
    flag_values: str
    flag_meanings: str


class NetcdfDMVariableSchema(NetcdfVariableBaseSchema):
    """Strict schema for data-mode variables."""
    var_type: VarType = VarType.DM
    flag_values: str
    flag_meanings: str


class NetcdfUncertaintyVariableSchema(NetcdfVariableBaseSchema):
    """Strict schema for uncertainty variables."""
    var_type: VarType = VarType.UNCERTAINTY
    units: str
    fill_value: str = Field(alias="_FillValue")


class NetcdfInstrumentVariableSchema(NetcdfVariableBaseSchema):
    """Relaxed schema for OceanSITES §5.3 umbrella and ancillary instrument variables."""
    var_type: VarType = VarType.INSTRUMENT
    long_name: Optional[str] = None


class OceanSitesOadsMetadataSchema(OadsMetadataSchema):
    netcdf_global_attributes: Optional[list[NetcdfGlobalAttributesSchema]] = []
    netcdf_dimensions: Optional[list[NetcdfDimensionSchema]] = []
    netcdf_variables: Optional[list[NetcdfVariableBaseSchema]] = []

OCEAN_SITES_GLOBAL_ATTR_FIELDS = (
    "site_code",
    "platform_code",
    "data_mode",
    "data_type",
    "format_version",
    "update_interval",
)

GLOBAL_ATTR_ENUM_FIELDS = {
    "data_mode": DataMode,
    "data_type": DataType,
    "format_version": FormatVersion,
}

VARIABLE_ENUM_FIELDS = {
    "var_type": VarType,
}