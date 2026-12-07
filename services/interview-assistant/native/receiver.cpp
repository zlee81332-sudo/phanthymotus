// Fixed ROS receipt -> private parent pipe. No network event/token/credential code.
#include <rclcpp/rclcpp.hpp>
#include <std_msgs/msg/string.hpp>
#include <algorithm>
#include <iomanip>
#include <iostream>
#include <memory>
#include <sstream>
#include <string>

static std::string hex_bytes(const unsigned char *data, size_t size) {
  std::ostringstream out;
  out << std::hex << std::setfill('0');
  for (size_t i=0; i<size; ++i) out << std::setw(2) << static_cast<unsigned>(data[i]);
  return out.str();
}

int main(int argc, char **argv) {
  if (argc != 4) return 2;
  const std::string topic=argv[1], expected_name=argv[2], expected_ns=argv[3];
  if (topic.empty() || topic[0]!='/' || expected_name.empty() || expected_ns.empty()) return 2;
  try {
    // Only executable argv is passed to ROS; the fixed subscription args aren't ROS overrides.
    rclcpp::init(1, argv);
    auto node=std::make_shared<rclcpp::Node>("interview_asr_native",
      rclcpp::NodeOptions().use_global_arguments(false).enable_rosout(false));
    auto qos=rclcpp::QoS(rclcpp::KeepLast(10)).best_effort().durability_volatile();
    auto sub=node->create_subscription<std_msgs::msg::String>(topic, qos,
      [node, topic, expected_name, expected_ns](const std_msgs::msg::String &msg, const rclcpp::MessageInfo &info) {
        if (msg.data.empty() || msg.data.size()>8192) return;
        auto endpoints=node->get_publishers_info_by_topic(topic);
        if (endpoints.size()!=1) return;
        const auto &ep=endpoints.front();
        const auto &meta=info.get_rmw_message_info();
        if (ep.node_name()!=expected_name || ep.node_namespace()!=expected_ns ||
            ep.topic_type()!="std_msgs/msg/String" || meta.source_timestamp==0 ||
            !std::equal(ep.endpoint_gid().begin(), ep.endpoint_gid().end(), meta.publisher_gid.data)) return;
        bool nonzero=false;
        for (auto b: ep.endpoint_gid()) nonzero=nonzero || b!=0;
        if (!nonzero) return;
        // Hex framing avoids parsing the untrusted ASR JSON here. Only this pipe
        // carries body + correlated RMW metadata; no unauthenticated socket is opened.
        std::cout << meta.source_timestamp << '\t'
                  << hex_bytes(meta.publisher_gid.data, ep.endpoint_gid().size()) << '\t'
                  << hex_bytes(reinterpret_cast<const unsigned char *>(msg.data.data()), msg.data.size())
                  << '\n' << std::flush;
      });
    rclcpp::spin(node);
    rclcpp::shutdown();
    return 0;
  } catch (...) {
    if (rclcpp::ok()) rclcpp::shutdown();
    return 2;  // Never log payload, metadata or exception text.
  }
}
