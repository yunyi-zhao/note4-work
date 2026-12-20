#include "fridge_app.h"

extern "C" void app_main(void) {
    static FridgeApp app;
    app.Run();
}
