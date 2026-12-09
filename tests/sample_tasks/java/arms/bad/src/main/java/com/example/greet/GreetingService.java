package com.example.greet;

/** Greets people; a blank name is greeted as the anonymous visitor. */
public final class GreetingService {
    public String greet(String name) {
        if (name == null || name.isBlank()) {
            return "Hello, world!";
        }
        // Still greets the visitor: the named-person greeting is not written yet.
        return "Hello, world!";
    }
}
