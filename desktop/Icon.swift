import AppKit

// A paper with a ribbon bookmark. Simplify the strokes for menu and Finder sizes.
let destination = URL(fileURLWithPath: CommandLine.arguments[1])
let ink = NSColor(srgbRed: 0.075, green: 0.32, blue: 0.79, alpha: 1)
let blue = NSColor(srgbRed: 0.13, green: 0.43, blue: 0.96, alpha: 1)

func drawIcon(_ pixels: Int) {
    let small = pixels <= 32
    let tile = NSBezierPath(roundedRect: NSRect(x: 98, y: 98, width: 828, height: 828),
                            xRadius: 188, yRadius: 188)
    NSGraphicsContext.saveGraphicsState()
    let shadow = NSShadow()
    shadow.shadowColor = NSColor(srgbRed: 0.04, green: 0.14, blue: 0.31, alpha: 0.18)
    shadow.shadowOffset = NSSize(width: 0, height: -CGFloat(pixels) * 0.016)
    shadow.shadowBlurRadius = CGFloat(pixels) * 0.03
    shadow.set()
    NSColor.white.setFill()
    tile.fill()
    NSGraphicsContext.restoreGraphicsState()
    NSColor(srgbRed: 0.80, green: 0.85, blue: 0.92, alpha: 1).setStroke()
    tile.lineWidth = small ? 13 : 6
    tile.stroke()

    let page = NSBezierPath(roundedRect: NSRect(x: 296, y: 247, width: 432, height: 530),
                            xRadius: 52, yRadius: 52)
    page.lineWidth = small ? 60 : 45
    ink.setStroke()
    page.stroke()
    let bookmark = NSBezierPath()
    bookmark.move(to: NSPoint(x: 522, y: 777))
    bookmark.line(to: NSPoint(x: 522, y: 550))
    bookmark.line(to: NSPoint(x: 585, y: 594))
    bookmark.line(to: NSPoint(x: 648, y: 550))
    bookmark.line(to: NSPoint(x: 648, y: 777))
    bookmark.close()
    blue.setFill()
    bookmark.fill()
    func rule(_ y: CGFloat, _ end: CGFloat) {
        let path = NSBezierPath()
        path.lineWidth = small ? 58 : 39
        path.lineCapStyle = .round
        path.move(to: NSPoint(x: 392, y: y))
        path.line(to: NSPoint(x: end, y: y))
        ink.setStroke()
        path.stroke()
    }
    if !small { rule(614, 446) }
    rule(472, 628)
    rule(367, 544)
}

for nominal in [16, 32, 128, 256, 512] {
    for scale in [1, 2] {
        let n = nominal * scale
        let rep = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: n, pixelsHigh: n,
           bitsPerSample: 8, samplesPerPixel: 4, hasAlpha: true, isPlanar: false,
           colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0)!
        NSGraphicsContext.saveGraphicsState()
        NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: rep)!
        NSGraphicsContext.current!.cgContext.scaleBy(x: CGFloat(n)/1024, y: CGFloat(n)/1024)
        drawIcon(n)
        NSGraphicsContext.restoreGraphicsState()
        let suffix = scale == 2 ? "@2x" : ""
        let file = "icon_\(nominal)x\(nominal)\(suffix).png"
        try rep.representation(using: .png, properties: [:])!.write(to: destination.appendingPathComponent(file))
    }
}
