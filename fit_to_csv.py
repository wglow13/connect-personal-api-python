import csv
import sys
from garmin_fit_sdk import Decoder, Stream

fit_path = sys.argv[1]
csv_path = sys.argv[2]

decoder = Decoder(Stream.from_file(fit_path))
messages, errors = decoder.read()
if errors:
    print("Problems reading the file:", errors)

# Every second-by-second reading is a "record" message.
records = messages.get("record_mesgs", [])
columns = sorted({key for record in records for key in record})

with open(csv_path, "w", newline="", encoding="utf-8") as handle:
    writer = csv.DictWriter(handle, fieldnames=columns, restval="")
    writer.writeheader()
    writer.writerows(records)

print(f"Wrote {len(records)} records to {csv_path}")
