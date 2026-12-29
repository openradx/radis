from io import BytesIO

import pandas as pd
from django.utils import formats

from ..models import Collection


def export_collection(collection: Collection) -> BytesIO:
    header = (
        "PACS",
        "Patient ID",
        "Patient Birth Date",
        "Study Date",
        "Study Description",
        "Study Instance UID",
        "Accession Number",
        "Modalities",
        "Content",
    )

    rows = []
    for report in collection.reports.live():  # type: ignore[attr-defined]
        birth_date = formats.date_format(report.patient_birth_date, "SHORT_DATE_FORMAT")
        study_date = formats.date_format(report.study_datetime, "SHORT_DATE_FORMAT")
        modalities = ", ".join(modality.code for modality in report.modalities.all())

        row = (
            report.pacs_name,
            report.patient_id,
            birth_date,
            study_date,
            report.study_description,
            report.study_instance_uid,
            report.accession_number,
            modalities,
            report.body,
        )
        rows.append(row)

    file = BytesIO()
    with pd.ExcelWriter(
        file,
        date_format=formats.get_format("SHORT_DATE_FORMAT"),
        engine="openpyxl",
    ) as writer:
        df = pd.DataFrame(rows, columns=header)
        df.to_excel(writer, index=False)

        # Report fields are text, but openpyxl infers a formula or error cell from
        # values like "=..." or "#N/A". A string cell shows them unchanged, and the
        # quote prefix keeps them text when a user edits the cell in Excel.
        for cells in writer.book.active.iter_rows(min_row=2):
            for cell in cells:
                cell.data_type = "s"
                cell.quotePrefix = True

    return file
