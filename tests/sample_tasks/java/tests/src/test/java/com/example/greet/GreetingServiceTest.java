package com.example.greet;

import static org.junit.jupiter.api.Assertions.assertEquals;

import org.junit.jupiter.api.Test;

class GreetingServiceTest {
    private final GreetingService service = new GreetingService();

    @Test
    void greets_the_person_by_name() {
        assertEquals("Hello, Ada!", service.greet("Ada"));
    }

    @Test
    void greets_a_blank_name_as_the_visitor() {
        assertEquals("Hello, world!", service.greet(""));
    }
}
