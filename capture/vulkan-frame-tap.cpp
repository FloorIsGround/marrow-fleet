// Process-local Vulkan explicit layer for capturing presented Minecraft frames
// from Marrow's disposable mc-driver client.
//
// Enabled only for the single mc-driver child process via VK_LAYER_PATH and
// VK_INSTANCE_LAYERS=VK_LAYER_MARROW_capture. Reads MARROW_CAPTURE_DIR and
// records raw BGRA8 frames plus monotonic timestamps only while
// <MARROW_CAPTURE_DIR>/take exists (toggled between scenario take_NN_in.png
// and take_NN_out.png cues). No desktop, unrelated windows, or game state are
// touched.
#include <vulkan/vk_layer.h>
#include <condition_variable>
#include <cstdarg>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <ctime>
#include <memory>
#include <mutex>
#include <string>
#include <thread>
#include <unistd.h>
#include <vector>

namespace {

static PFN_vkGetInstanceProcAddr instanceProc;
static PFN_vkGetDeviceProcAddr deviceProc;
static PFN_vkSetDeviceLoaderData registerData;
static VkInstance instanceHandle;
static VkDevice device;
static VkPhysicalDevice physical;
static uint32_t queueFamily;
static std::string directory;
static FILE* raw = nullptr;
static FILE* timing = nullptr;

static void logmsg(const char* fmt, ...) {
    if (directory.empty()) return;
    FILE* f = fopen((directory + "/camera.log").c_str(), "a");
    if (f) {
        va_list args;
        va_start(args, fmt);
        vfprintf(f, fmt, args);
        va_end(args);
        fclose(f);
    }
}

#define INS(n) reinterpret_cast<PFN_vk##n>(instanceProc(instanceHandle, "vk" #n))
#define DEV(n) reinterpret_cast<PFN_vk##n>(deviceProc(device, "vk" #n))

static uint64_t now_ns() {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return uint64_t(ts.tv_sec) * 1000000000ULL + ts.tv_nsec;
}

VKAPI_ATTR static VkResult VKAPI_CALL initInstance(const VkInstanceCreateInfo* ci,
                                                   const VkAllocationCallbacks* alloc, VkInstance* out) {
    auto* chain = (VkLayerInstanceCreateInfo*)ci->pNext;
    while (chain && (chain->sType != VK_STRUCTURE_TYPE_LOADER_INSTANCE_CREATE_INFO ||
                     chain->function != VK_LAYER_LINK_INFO))
        chain = (VkLayerInstanceCreateInfo*)chain->pNext;
    if (!chain) return VK_ERROR_INITIALIZATION_FAILED;
    instanceProc = chain->u.pLayerInfo->pfnNextGetInstanceProcAddr;
    chain->u.pLayerInfo = chain->u.pLayerInfo->pNext;
    auto create = (PFN_vkCreateInstance)instanceProc(nullptr, "vkCreateInstance");
    auto result = create(ci, alloc, out);
    if (result == VK_SUCCESS) instanceHandle = *out;
    directory = getenv("MARROW_CAPTURE_DIR") ? getenv("MARROW_CAPTURE_DIR") : "";
    if (!directory.empty()) logmsg("Instance %d pid %d\n", result, getpid());
    return result;
}

VKAPI_ATTR static VkResult VKAPI_CALL initDevice(VkPhysicalDevice phys, const VkDeviceCreateInfo* ci,
                                                 const VkAllocationCallbacks* alloc, VkDevice* out) {
    auto* links = (VkLayerDeviceCreateInfo*)ci->pNext;
    while (links && (links->sType != VK_STRUCTURE_TYPE_LOADER_DEVICE_CREATE_INFO ||
                     links->function != VK_LAYER_LINK_INFO))
        links = (VkLayerDeviceCreateInfo*)links->pNext;
    if (!links) return VK_ERROR_INITIALIZATION_FAILED;
    for (auto* p = (VkLayerDeviceCreateInfo*)ci->pNext; p; p = (VkLayerDeviceCreateInfo*)p->pNext)
        if (p->sType == VK_STRUCTURE_TYPE_LOADER_DEVICE_CREATE_INFO && p->function == VK_LOADER_DATA_CALLBACK)
            registerData = p->u.pfnSetDeviceLoaderData;
    deviceProc = links->u.pLayerInfo->pfnNextGetDeviceProcAddr;
    auto create =
        (PFN_vkCreateDevice)links->u.pLayerInfo->pfnNextGetInstanceProcAddr(instanceHandle, "vkCreateDevice");
    links->u.pLayerInfo = links->u.pLayerInfo->pNext;
    VkResult r = create(phys, ci, alloc, out);
    if (r == VK_SUCCESS) {
        device = *out;
        physical = phys;
        queueFamily = ci->pQueueCreateInfos[0].queueFamilyIndex;
        logmsg("Device family=%u\n", queueFamily);
    }
    return r;
}

static VkSwapchainKHR swapchain;
static VkExtent2D extent;
static std::vector<VkImage> images;
static VkCommandPool pool;
static VkCommandBuffer cb;
static VkFence fence;
static VkBuffer buffer;
static VkDeviceMemory memory;
static void* pixels = nullptr;
static size_t bytes = 0;
static std::string mark;

// Queue timestamps alongside frame pixels so I/O backpressure does not stall
// the present thread; 96 slots absorb ~0.8 s at 120 Hz.
constexpr size_t limit = 96;
struct Frame {
    std::unique_ptr<unsigned char[]> pixels;
    uint64_t start, copied;
};
static Frame slots[limit];
static std::thread writer;
static std::mutex guard;
static std::condition_variable ready;
static size_t requested = 0, saved = 0, highWater = 0;
static bool closing = false;

static void storeFrame() {
    std::unique_lock<std::mutex> lock(guard);
    while (true) {
        ready.wait(lock, [] { return closing || saved != requested; });
        if (closing && saved == requested) break;
        const auto& frame = slots[saved % limit];
        lock.unlock();
        if (fwrite(frame.pixels.get(), 1, bytes, raw) != bytes) logmsg("Error writing frame %zu\n", saved);
        if (fprintf(timing, "%lu %lu\n", frame.start, frame.copied) < 0)
            logmsg("Error writing timing %zu\n", saved);
        lock.lock();
        ++saved;
        ready.notify_all();
    }
    if (fflush(raw)) logmsg("Error flushing frame data\n");
    if (fflush(timing)) logmsg("Error flushing frame timestamps\n");
    logmsg("Saved %zu frames, peak queue %zu of %zu\n", saved, highWater, limit);
}

static void queueFrame(uint64_t start) {
    if (!writer.joinable()) {
        closing = false;
        writer = std::thread(storeFrame);
    }
    std::unique_lock<std::mutex> lock(guard);
    ready.wait(lock, [] { return requested - saved < limit; });
    auto& frame = slots[requested % limit];
    lock.unlock();
    if (!frame.pixels) frame.pixels.reset(new unsigned char[bytes]);
    memcpy(frame.pixels.get(), pixels, bytes);
    frame.start = start;
    frame.copied = now_ns();
    lock.lock();
    ++requested;
    if (requested - saved > highWater) highWater = requested - saved;
    ready.notify_all();
}

static void flushFile() {
    if (writer.joinable()) {
        {
            std::lock_guard<std::mutex> lock(guard);
            closing = true;
            ready.notify_all();
        }
        writer.join();
    }
    for (auto& frame : slots) frame.pixels.reset();
}

struct CloseWriter {
    ~CloseWriter() { flushFile(); }
};
static CloseWriter onexitWriter;

static void cleanup() {
    flushFile();
    swapchain = nullptr;
    images.clear();
    if (raw) {
        fclose(raw);
        raw = nullptr;
    }
    if (timing) {
        fclose(timing);
        timing = nullptr;
    }
    if (pixels) {
        DEV(UnmapMemory)(device, memory);
        pixels = nullptr;
    }
    if (pool) {
        DEV(DestroyCommandPool)(device, pool, nullptr);
        pool = nullptr;
    }
    if (fence) {
        DEV(DestroyFence)(device, fence, nullptr);
        fence = nullptr;
    }
    if (buffer) {
        DEV(DestroyBuffer)(device, buffer, nullptr);
        buffer = nullptr;
    }
    if (memory) {
        DEV(FreeMemory)(device, memory, nullptr);
        memory = nullptr;
    }
}

VKAPI_ATTR static void VKAPI_CALL stopDevice(VkDevice d, const VkAllocationCallbacks* a) {
    auto fn = (PFN_vkDestroyDevice)deviceProc(d, "vkDestroyDevice");
    if (d == device) cleanup();
    fn(d, a);
}

VKAPI_ATTR static VkResult VKAPI_CALL initChain(VkDevice d, const VkSwapchainCreateInfoKHR* ci,
                                                const VkAllocationCallbacks* a, VkSwapchainKHR* out) {
    auto create = (PFN_vkCreateSwapchainKHR)deviceProc(d, "vkCreateSwapchainKHR");
    auto settings = *ci;
    VkSurfaceCapabilitiesKHR caps{};
    auto getcaps = INS(GetPhysicalDeviceSurfaceCapabilitiesKHR);
    bool ok = ci->imageFormat == VK_FORMAT_B8G8R8A8_UNORM && d == device && !directory.empty() && getcaps &&
              getcaps(physical, ci->surface, &caps) == VK_SUCCESS &&
              (caps.supportedUsageFlags & VK_IMAGE_USAGE_TRANSFER_SRC_BIT);
    if (ok) settings.imageUsage |= VK_IMAGE_USAGE_TRANSFER_SRC_BIT;
    VkResult r = create(d, &settings, a, out);
    logmsg("Swapchain %d enabled %d %ux%u format=%d\n", r, ok, ci->imageExtent.width, ci->imageExtent.height,
           ci->imageFormat);
    if (r == VK_SUCCESS && ok) {
        cleanup();
        swapchain = *out;
        extent = ci->imageExtent;
        uint32_t n = 0;
        DEV(GetSwapchainImagesKHR)(device, swapchain, &n, nullptr);
        images.resize(n);
        DEV(GetSwapchainImagesKHR)(device, swapchain, &n, images.data());
        mark = directory + "/take";
    }
    return r;
}

#define CHECK(v)                                                                                             \
    do {                                                                                                     \
        auto r = (v);                                                                                        \
        if (r != VK_SUCCESS) {                                                                               \
            logmsg("Error %d line %d\n", r, __LINE__);                                                       \
            return false;                                                                                    \
        }                                                                                                    \
    } while (0)

static bool prepare() {
    VkCommandPoolCreateInfo cp{VK_STRUCTURE_TYPE_COMMAND_POOL_CREATE_INFO};
    cp.queueFamilyIndex = queueFamily;
    cp.flags = VK_COMMAND_POOL_CREATE_RESET_COMMAND_BUFFER_BIT;
    CHECK(DEV(CreateCommandPool)(device, &cp, nullptr, &pool));
    VkCommandBufferAllocateInfo ca{VK_STRUCTURE_TYPE_COMMAND_BUFFER_ALLOCATE_INFO};
    ca.commandPool = pool;
    ca.commandBufferCount = 1;
    CHECK(DEV(AllocateCommandBuffers)(device, &ca, &cb));
    if (registerData) CHECK(registerData(device, cb));
    VkFenceCreateInfo fc{VK_STRUCTURE_TYPE_FENCE_CREATE_INFO};
    CHECK(DEV(CreateFence)(device, &fc, nullptr, &fence));
    bytes = size_t(extent.width) * extent.height * 4;
    VkBufferCreateInfo bc{VK_STRUCTURE_TYPE_BUFFER_CREATE_INFO};
    bc.size = bytes;
    bc.usage = VK_BUFFER_USAGE_TRANSFER_DST_BIT;
    CHECK(DEV(CreateBuffer)(device, &bc, nullptr, &buffer));
    VkMemoryRequirements req;
    DEV(GetBufferMemoryRequirements)(device, buffer, &req);
    VkPhysicalDeviceMemoryProperties mp;
    INS(GetPhysicalDeviceMemoryProperties)(physical, &mp);
    int index = -1;
    for (uint32_t j = 0; j < mp.memoryTypeCount; j++) {
        auto flags = mp.memoryTypes[j].propertyFlags;
        if ((req.memoryTypeBits & (1u << j)) && (flags & VK_MEMORY_PROPERTY_HOST_VISIBLE_BIT) &&
            (flags & VK_MEMORY_PROPERTY_HOST_COHERENT_BIT)) {
            index = int(j);
            if (flags & VK_MEMORY_PROPERTY_HOST_CACHED_BIT) break;
        }
    }
    if (index < 0) {
        logmsg("Error: no coherent host-visible memory\n");
        return false;
    }
    VkMemoryAllocateInfo ma{VK_STRUCTURE_TYPE_MEMORY_ALLOCATE_INFO};
    ma.allocationSize = req.size;
    ma.memoryTypeIndex = index;
    CHECK(DEV(AllocateMemory)(device, &ma, nullptr, &memory));
    CHECK(DEV(BindBufferMemory)(device, buffer, memory, 0));
    CHECK(DEV(MapMemory)(device, memory, 0, bytes, 0, &pixels));
    logmsg("Capture %ux%u BGRA8, %zu bytes\n", extent.width, extent.height, bytes);
    return true;
}

static bool grab(VkQueue q, const VkPresentInfoKHR* p) {
    if (!pixels && !prepare()) {
        cleanup();
        return false;
    }
    auto start = now_ns();
    if (!raw) {
        raw = fopen((directory + "/picture.raw").c_str(), "ab");
        timing = fopen((directory + "/frames.txt").c_str(), "a");
        if (!raw || !timing) {
            logmsg("Error opening capture files\n");
            cleanup();
            return false;
        }
    }
    auto index = p->pImageIndices[0];
    if (index >= images.size()) return false;
    CHECK(DEV(ResetCommandBuffer)(cb, 0));
    VkCommandBufferBeginInfo bi{VK_STRUCTURE_TYPE_COMMAND_BUFFER_BEGIN_INFO};
    bi.flags = VK_COMMAND_BUFFER_USAGE_ONE_TIME_SUBMIT_BIT;
    CHECK(DEV(BeginCommandBuffer)(cb, &bi));
    VkImageMemoryBarrier b{VK_STRUCTURE_TYPE_IMAGE_MEMORY_BARRIER};
    b.image = images[index];
    b.oldLayout = VK_IMAGE_LAYOUT_PRESENT_SRC_KHR;
    b.newLayout = VK_IMAGE_LAYOUT_TRANSFER_SRC_OPTIMAL;
    b.srcQueueFamilyIndex = b.dstQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED;
    b.dstAccessMask = VK_ACCESS_TRANSFER_READ_BIT;
    b.subresourceRange = {VK_IMAGE_ASPECT_COLOR_BIT, 0, 1, 0, 1};
    DEV(CmdPipelineBarrier)(cb, VK_PIPELINE_STAGE_ALL_COMMANDS_BIT, VK_PIPELINE_STAGE_TRANSFER_BIT, 0, 0,
                            nullptr, 0, nullptr, 1, &b);
    VkBufferImageCopy c{};
    c.imageSubresource = {VK_IMAGE_ASPECT_COLOR_BIT, 0, 0, 1};
    c.imageExtent = {extent.width, extent.height, 1};
    DEV(CmdCopyImageToBuffer)(cb, b.image, b.newLayout, buffer, 1, &c);
    b.srcAccessMask = b.dstAccessMask;
    b.dstAccessMask = 0;
    std::swap(b.oldLayout, b.newLayout);
    DEV(CmdPipelineBarrier)(cb, VK_PIPELINE_STAGE_TRANSFER_BIT, VK_PIPELINE_STAGE_BOTTOM_OF_PIPE_BIT, 0, 0,
                            nullptr, 0, nullptr, 1, &b);
    VkMemoryBarrier host{VK_STRUCTURE_TYPE_MEMORY_BARRIER};
    host.srcAccessMask = VK_ACCESS_TRANSFER_WRITE_BIT;
    host.dstAccessMask = VK_ACCESS_HOST_READ_BIT;
    DEV(CmdPipelineBarrier)(cb, VK_PIPELINE_STAGE_TRANSFER_BIT, VK_PIPELINE_STAGE_HOST_BIT, 0, 1, &host, 0,
                            nullptr, 0, nullptr);
    CHECK(DEV(EndCommandBuffer)(cb));
    CHECK(DEV(ResetFences)(device, 1, &fence));
    static std::vector<VkPipelineStageFlags> stages;
    stages.resize(p->waitSemaphoreCount, VK_PIPELINE_STAGE_ALL_COMMANDS_BIT);
    VkSubmitInfo si{VK_STRUCTURE_TYPE_SUBMIT_INFO};
    si.waitSemaphoreCount = p->waitSemaphoreCount;
    si.pWaitSemaphores = p->pWaitSemaphores;
    si.pWaitDstStageMask = stages.data();
    si.commandBufferCount = 1;
    si.pCommandBuffers = &cb;
    CHECK(DEV(QueueSubmit)(q, 1, &si, fence));
    if (DEV(WaitForFences)(device, 1, &fence, VK_TRUE, UINT64_MAX) == VK_SUCCESS) {
        queueFrame(start);
    } else {
        logmsg("Error waiting for readback fence\n");
    }
    return true;
}

VKAPI_ATTR static VkResult VKAPI_CALL present(VkQueue q, const VkPresentInfoKHR* p) {
    auto pn = *p;
    if (swapchain && p->swapchainCount == 1 && p->pSwapchains[0] == swapchain &&
        access(mark.c_str(), F_OK) == 0 && grab(q, p)) {
        pn.waitSemaphoreCount = 0;
        pn.pWaitSemaphores = nullptr;
    }
    return DEV(QueuePresentKHR)(q, &pn);
}

static PFN_vkVoidFunction identify(const char* name) {
    if (!strcmp(name, "vkCreateSwapchainKHR")) return (PFN_vkVoidFunction)initChain;
    if (!strcmp(name, "vkQueuePresentKHR")) return (PFN_vkVoidFunction)present;
    if (!strcmp(name, "vkDestroyDevice")) return (PFN_vkVoidFunction)stopDevice;
    return nullptr;
}

VKAPI_ATTR static PFN_vkVoidFunction VKAPI_CALL deviceQuery(VkDevice d, const char* name) {
    if (!strcmp(name, "vkGetDeviceProcAddr")) return (PFN_vkVoidFunction)deviceQuery;
    if (auto fn = identify(name)) return fn;
    return deviceProc ? deviceProc(d, name) : nullptr;
}

VKAPI_ATTR static PFN_vkVoidFunction VKAPI_CALL instanceQuery(VkInstance i, const char* name) {
    if (!strcmp(name, "vkCreateInstance")) return (PFN_vkVoidFunction)initInstance;
    if (!strcmp(name, "vkCreateDevice")) return (PFN_vkVoidFunction)initDevice;
    if (!strcmp(name, "vkGetInstanceProcAddr")) return (PFN_vkVoidFunction)instanceQuery;
    if (!strcmp(name, "vkGetDeviceProcAddr")) return (PFN_vkVoidFunction)deviceQuery;
    if (auto fn = identify(name)) return fn;
    return instanceProc ? instanceProc(i, name) : nullptr;
}

} // namespace

extern "C" VKAPI_ATTR VkResult VKAPI_CALL
vkNegotiateLoaderLayerInterfaceVersion(VkNegotiateLayerInterface* v) {
    if (!v || v->loaderLayerInterfaceVersion < 2) return VK_ERROR_INITIALIZATION_FAILED;
    v->loaderLayerInterfaceVersion = 2;
    v->pfnGetInstanceProcAddr = instanceQuery;
    v->pfnGetDeviceProcAddr = deviceQuery;
    v->pfnGetPhysicalDeviceProcAddr = nullptr;
    return VK_SUCCESS;
}
