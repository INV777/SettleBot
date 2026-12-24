# Limits on uploaded files

[Back to the README](../README.md) · [What you can give it](running.md#what-you-can-give-it)

An Excel file is a zip of XML, so a small one can ask for a lot of work. A 1.8 KB workbook with one cell in the last column of the last row used to keep a server thread busy for more than 90 seconds, and a 1 MB one can unpack to 500 MB. These limits stop such a file early, with a message that says what to change.

| Limit | Local | Public demo | Why this much |
| --- | --- | --- | --- |
| Size of the upload | 25 MB | 2 MB | Checked while it arrives, so a larger one never fills memory |
| Excel file once unzipped | 100 MB | 100 MB | 20,000 rows of 30 columns are about 25 MB |
| Cells in the whole file | 1,000,000 | 100,000 | 20,000 rows of 50 columns. Text counts once more per 100 characters |
| Rows checked in a sheet | 20,000 | 300 lines per run | As before |
| Columns in a sheet | 200 | 200 | Bank and accounts exports have fewer than 60 |
| Sheets or tables | 200 | 200 | A GSTR-2B has 29 |
| Text in one cell | 500 characters | 500 characters | The rest is left out, and the preview says how many cells that touched |
| Files read at once | 1 | 1 | Others wait up to 20 seconds, then are asked to try again |

A sheet with no headings and more than 8 columns of numbers is no longer matched by trying every pair of columns. The preview asks you to choose them.

An upload nobody starts a run from is deleted after a day (an hour in the demo), since it holds bank details.

The limits are constants at the top of `settlebot/importer.py` and `settlebot/web/app.py`.
