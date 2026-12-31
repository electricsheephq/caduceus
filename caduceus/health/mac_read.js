// osascript -l JavaScript mac_read.js FILE OUT MAXPAGES: read a PDF or a picture on this Mac, with what macOS has (PDFKit, Vision).
// Writes one picture per page into OUT and prints JSON. It opens no network connection and changes nothing else.
ObjC.import("Foundation"); ObjC.import("AppKit"); ObjC.import("PDFKit"); ObjC.import("Vision"); ObjC.import("ImageIO");
const round = n => +n.toFixed(4);

function save(cg, out, n) {
  const png = $.NSBitmapImageRep.alloc.initWithCGImage(cg).representationUsingTypeProperties($.NSBitmapImageFileTypePNG, $.NSDictionary.dictionary);
  if (!png.writeToFileAtomically(out + "/page-" + n + ".png", true)) throw new Error("cannot write the page");
  return png;
}

// Each line: [text, left, middle (0 = top), height, slope, right]. The slope lets a tilted photo be put into rows.
function look(png) {
  const request = $.VNRecognizeTextRequest.alloc.init; request.recognitionLevel = 0; request.usesLanguageCorrection = false;
  request.recognitionLanguages = $(["en-US"]); request.automaticallyDetectsLanguage = false;  // else "145" can become "145ł"
  const handler = $.VNImageRequestHandler.alloc.initWithDataOptions(png, $.NSDictionary.dictionary);
  if (!handler.performRequestsError($([request]), null)) throw new Error("text recognition failed");
  return ObjC.unwrap(request.results).map(o => {
    const a = o.bottomLeft, b = o.bottomRight, t = o.topLeft;
    return [ObjC.unwrap(ObjC.unwrap(o.topCandidates(1))[0].string), round(a.x), round(1 - (a.y + t.y) / 2), round(Math.abs(t.y - a.y)),
            b.x - a.x > 0.05 ? round((a.y - b.y) / (b.x - a.x)) : null, round(b.x)];
  });
}

function pdf(url, out, most) {
  const doc = $.PDFDocument.alloc.initWithURL(url);
  if (doc.isNil()) throw new Error("not a readable PDF");
  if (doc.isLocked) return {locked: true, pages: []};
  const pages = [], total = +doc.pageCount;  // 64-bit numbers arrive as text
  for (let i = 0; i < Math.min(total, most); i++) {
    const page = doc.pageAtIndex(i), box = page.boundsForBox($.kPDFDisplayBoxCropBox), rotation = +page.rotation, turned = rotation % 180 !== 0;
    const zoom = Math.min(2.5, 5000 / Math.max(box.size.width, box.size.height));  // a page can claim to be metres wide
    const size = turned ? $.NSMakeSize(box.size.height * zoom, box.size.width * zoom) : $.NSMakeSize(box.size.width * zoom, box.size.height * zoom);
    const png = save(page.thumbnailOfSizeForBox(size, $.kPDFDisplayBoxCropBox).CGImageForProposedRectContextHints(null, $(), $()), out, i + 1);
    const text = ObjC.unwrap(page.string) || "";
    if (text.replace(/\s/g, "").length < 20 || rotation) { pages.push({page: i + 1, how: "picture", lines: look(png)}); continue; }
    const lines = ObjC.unwrap(page.selectionForRect(box).selectionsByLine).map(s => {
      const r = s.boundsForPage(page);
      return [ObjC.unwrap(s.string), round((r.origin.x - box.origin.x) / box.size.width),
              round(1 - (r.origin.y + r.size.height / 2 - box.origin.y) / box.size.height), round(r.size.height / box.size.height), 0];
    });
    // A scan can carry a hidden text layer that some other program guessed, so the page is also read as a picture.
    pages.push({page: i + 1, how: "text", lines, seen: look(png)});
  }
  return {pages, total};
}

function picture(url, out) {
  const source = $.CGImageSourceCreateWithURL(url, null);
  const options = $({kCGImageSourceCreateThumbnailFromImageAlways: true, kCGImageSourceCreateThumbnailWithTransform: true,
                     kCGImageSourceThumbnailMaxPixelSize: 4000});  // turned the way the phone was held
  const image = $.CGImageSourceCreateThumbnailAtIndex(source, 0, options);
  return {pages: [{page: 1, how: "picture", lines: look(save(image, out, 1))}], total: 1};
}

function run(argv) {
  const url = $.NSURL.fileURLWithPath(argv[0]);
  return JSON.stringify(/\.pdf$/i.test(argv[0]) ? pdf(url, argv[1], +argv[2]) : picture(url, argv[1]));
}
