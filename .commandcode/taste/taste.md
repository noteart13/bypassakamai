# Taste (Continuously Learned by [CommandCode][cmd])

[cmd]: https://commandcode.ai/

# communication
- Respond in Vietnamese when the user communicates in Vietnamese for reporting bugs, requesting changes, and giving feedback. Confidence: 0.80

# code-reuse
- Trước khi viết code mới, kiểm tra codebase hiện tại xem đã có module/class/function liên quan chưa. Nếu có thì tái sử dụng và chỉnh sửa, không tạo code trùng lặp. Chỉ viết mới khi chưa có. Confidence: 0.80

# logging
- Luôn ghi rõ số lượng record cụ thể thay vì ghi "unknown" trong log/kết quả. Confidence: 0.70

# data-schema
- Chỉ dùng 8 fields trong canonical payload: url, address, status, state_slug, source, suburb, postcode, search_url, không thêm fields không cần thiết. Confidence: 0.70

# deduplication
- Khi không có listing_key, xác định duplicate dựa trên tổ hợp url + suburb + postcode thay vì thêm listing_key vào canonical schema. Confidence: 0.70

# data-validation
- Khi migrate property records, luôn override state_slug từ URL (không chỉ khi missing) để tránh dùng bucket metadata cũ bị sai. Đồng thời set source mặc định là "property.com.au". Confidence: 0.70

