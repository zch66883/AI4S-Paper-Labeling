import AppKit
// Draw at each target size to preserve clean small icon outlines.
let destination = URL(fileURLWithPath: CommandLine.arguments[1])
let teal = NSColor(srgbRed: 0.025, green: 0.38, blue: 0.39, alpha: 1)
let mint = NSColor(srgbRed: 0.17, green: 0.78, blue: 0.67, alpha: 1)
func path(_ pts: [(CGFloat, CGFloat)], width: CGFloat, color: NSColor) {
    let line = NSBezierPath()
    line.lineWidth = width
    line.lineCapStyle = .round
    line.lineJoinStyle = .round
    for (i, pt) in pts.enumerated() {
        let point = NSPoint(x: pt.0, y: pt.1)
        if i == 0 { line.move(to: point) } else { line.line(to: point) }
    }
    color.setStroke()
    line.stroke()
}
for nominal in [16, 32, 128, 256, 512] {
    for multiplier in [1,2] {
        let n = nominal * multiplier
        let rep = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: n, pixelsHigh: n,
           bitsPerSample: 8, samplesPerPixel: 4, hasAlpha: true, isPlanar: false,
           colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0)!
        NSGraphicsContext.saveGraphicsState()
        NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: rep)!
        NSGraphicsContext.current!.cgContext.scaleBy(x: CGFloat(n)/1024, y: CGFloat(n)/1024)
        let bg = NSBezierPath(roundedRect: NSRect(x: 99, y: 99, width: 826, height: 826), xRadius: 185, yRadius: 185)
        NSGradient(starting: mint, ending: teal)!.draw(in: bg, angle: -65)
        let page = NSBezierPath(roundedRect: NSRect(x: 285,y: 248,width: 382,height: 535), xRadius: 50,yRadius: 50)
        page.lineWidth = 45
        NSColor.white.setStroke()
        page.stroke()
        path([(386,656),(562,656)],width: 38,color:.white)
        path([(386,558),(518,558)],width: 38,color:.white)
        let lens = NSBezierPath(ovalIn: NSRect(x: 506,y: 291,width: 238,height: 238))
        teal.setFill()
        lens.fill()
        lens.lineWidth = 41
        NSColor.white.setStroke()
        lens.stroke()
        path([(713,322),(795,240)],width: 54,color:.white)
        NSGraphicsContext.restoreGraphicsState()
        let suffix = multiplier == 2 ? "@2x" : ""
        let file = "icon_\(nominal)x\(nominal)\(suffix).png"
        try rep.representation(using: .png, properties: [:])!.write(to: destination.appendingPathComponent(file))
    }
}
