#import <Cocoa/Cocoa.h>
#import <ApplicationServices/ApplicationServices.h>

static id attribute(AXUIElementRef element, CFStringRef key) {
    CFTypeRef value = NULL;
    if (AXUIElementCopyAttributeValue(element, key, &value) != kAXErrorSuccess) return nil;
    return CFBridgingRelease(value);
}

static BOOL visit(AXUIElementRef element, NSString *action, int depth, NSMutableSet *seen) {
    if (depth > 24 || [seen containsObject:(__bridge id)element]) return NO;
    [seen addObject:(__bridge id)element];
    NSString *role = attribute(element, kAXRoleAttribute);
    NSString *title = attribute(element, kAXTitleAttribute);
    NSString *description = attribute(element, kAXDescriptionAttribute);
    if ([action hasPrefix:@"input:"] && [role isEqual:@"AXTextField"]) {
        pid_t pid = 0;
        if (AXUIElementGetPid(element, &pid) != kAXErrorSuccess) return NO;
        NSRunningApplication *owner = [NSRunningApplication runningApplicationWithProcessIdentifier:pid];
        [owner activateWithOptions:NSApplicationActivateIgnoringOtherApps];
        [NSThread sleepForTimeInterval:0.15];
        AXUIElementSetAttributeValue(element, kAXFocusedAttribute, kCFBooleanTrue);
        [NSThread sleepForTimeInterval:.15];
        NSString *text = [action substringFromIndex:6];
        CFRange all = CFRangeMake(0, [attribute(element, kAXValueAttribute) length]);
        AXValueRef selection = AXValueCreate(kAXValueCFRangeType, &all);
        AXUIElementSetAttributeValue(element, kAXSelectedTextRangeAttribute, selection);
        CFRelease(selection);
        if (![attribute(element, kAXFocusedAttribute) boolValue]) return NO;
        UniChar chars[text.length + 1];
        [text getCharacters:chars range:NSMakeRange(0, text.length)];
        for (int i = 0; i < 2; i++) {
            CGEventRef key = CGEventCreateKeyboardEvent(NULL, 0, i == 0);
            CGEventKeyboardSetUnicodeString(key, text.length, chars);
            CGEventPostToPid(pid, key);
            CFRelease(key);
        }
        [NSThread sleepForTimeInterval:.15];
        return [attribute(element, kAXValueAttribute) isEqual:text];
    }
    if ([action isEqual:@"icon"] && [role isEqual:@"AXMenuBarItem"]) {
        CGPoint origin;
        CGSize size;
        id position = attribute(element, kAXPositionAttribute);
        id dimensions = attribute(element, kAXSizeAttribute);
        if (!position || !dimensions ||
            !AXValueGetValue((__bridge AXValueRef)position, kAXValueCGPointType, &origin) ||
            !AXValueGetValue((__bridge AXValueRef)dimensions, kAXValueCGSizeType, &size)) return NO;
        CGPoint center = CGPointMake(origin.x + size.width / 2, origin.y + size.height / 2);
        AXUIElementRef system = AXUIElementCreateSystemWide(), hit = NULL;
        AXUIElementCopyElementAtPosition(system, center.x, center.y, &hit);
        CFRelease(system);
        pid_t target = 0, actual = 0;
        AXUIElementGetPid(element, &target);
        if (hit) { AXUIElementGetPid(hit, &actual); CFRelease(hit); }
        if (actual != target) return AXUIElementPerformAction(element, kAXPressAction) == kAXErrorSuccess;
        for (int i = 0; i < 2; ++i) {
            CGEventRef event = CGEventCreateMouseEvent(NULL, i ? kCGEventLeftMouseUp : kCGEventLeftMouseDown,
                                                      center, kCGMouseButtonLeft);
            CGEventPost(kCGHIDEventTap, event);
            CFRelease(event);
        }
        return YES;
    }
    if ([action isEqual:@"list"]) {
        id value = attribute(element, kAXValueAttribute);
        printf("%s %s %s %s\n", role.UTF8String ?: "", title.UTF8String ?: "",
               description.UTF8String ?: "", [value isKindOfClass:NSString.class] ? [value UTF8String] : "");
    }
    if ([role isEqual:@"AXButton"] && ([title isEqual:action] || [description isEqual:action] ||
        [attribute(element, kAXIdentifierAttribute) isEqual:action]) &&
        [attribute(element, kAXEnabledAttribute) boolValue]) {
        return AXUIElementPerformAction(element, kAXPressAction) == kAXErrorSuccess;
    }
    for (id child in attribute(element, kAXChildrenAttribute)) {
        if (visit((__bridge AXUIElementRef)child, action, depth + 1, seen)) return YES;
    }
    return NO;
}

int main(int argc, char **argv) {
    @autoreleasepool {
        if (argc != 3) return 2;
        AXUIElementRef app = AXUIElementCreateApplication(atoi(argv[1]));
        NSString *action = @(argv[2]);
        BOOL success = [action isEqual:@"list"];
        id extras = [action isEqual:@"icon"] ? attribute(app, CFSTR("AXExtrasMenuBar")) : nil;
        NSArray *roots = extras ? @[extras] : attribute(app, kAXWindowsAttribute);
        for (id window in roots) {
            if (visit((__bridge AXUIElementRef)window, action, 0, [NSMutableSet set])) {
                success = YES;
                break;
            }
        }
        CFRelease(app);
        return success ? 0 : 1;
    }
}
